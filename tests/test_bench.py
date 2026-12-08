# SPDX-License-Identifier: AGPL-3.0-or-later
"""Benchmark suite on reference rooms (KAN-27, US-012).

AC 1: `make bench` measures runtime, peak VRAM, registered frames, scale error, PSNR/SSIM and
      search hits in the top 3 (n/a while the stage does not exist).
AC 2: results as a CSV/Markdown report compared with the previous run.
AC (PO, KAN-41): 60 m² reference apartment in <= 60 min (Q-1), measurement documented.
PM conditions: private room list gitignored; reports name private rooms by id and category
only; `bench.gpu_busy` in the error catalog; eval_at = [] changes nothing (tests/test_recon.py).
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog
import yaml

from dronescan.common import bench, error_catalog
from dronescan.common.bench import (
    CONFIG_DEFAULT,
    LOCAL_ROOMS_DEFAULT,
    BenchError,
    BenchRun,
    Room,
    RoomResult,
    collect,
    find_previous,
    judge,
    load_config,
    require_free_gpu,
    to_csv,
    to_markdown,
)
from dronescan.common.config import load_settings
from dronescan.common.progress import progress_file, write_progress
from dronescan.common.stage import MANIFEST_NAME, Manifest
from dronescan.server.eta import EtaTrace, StageTrace
from tests.test_scan_import import require_ffmpeg  # noqa: F401  (fixture)
from tests.test_server_eta import flight, write_manifest, write_scan

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_CLIP = "Wohnung_Mueller_Kueche.mp4"  # a name that must never show up in reports
GPUS = "0, 00000000:01:00.0, NVIDIA GeForce GTX 1060 6GB\n1, 00000000:02:00.0, RTX 2070 SUPER\n"


def completed(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, "")


def smi(apps: str = "") -> bench.Runner:
    """Fake nvidia-smi: two GPUs, compute processes given as `bus, pid` lines."""

    def run(args: list[str], _: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return completed(GPUS if "--query-gpu=index,pci.bus_id,name" in args else apps)

    return run


def manifest(stage: str, metrics: dict[str, Any], status: str = "ok", **extra: Any) -> Manifest:
    now = datetime.now(UTC)
    return Manifest(
        stage=stage,
        version="1",
        profile="low_vram_6gb",
        inputs={},
        params={},
        tools={},
        started=now,
        finished=now,
        peak_vram_mb=extra.pop("peak", None),
        status=status,  # type: ignore[arg-type]
        exit_code=0 if status == "ok" else 1,
        metrics=metrics,
        **extra,
    )


METRICS: dict[str, tuple[dict[str, Any], float | None]] = {
    "ingest": ({}, None),
    "sfm": (
        {
            "keyframes": 30,
            "registered_images": 29,
            "registration_ratio": 0.9666,
            "mean_reprojection_error_px": 0.61,
            "points": 8752,
        },
        844.0,
    ),
    "recon": (
        {
            "psnr_db": 24.5,
            "ssim": 0.86,
            "gaussians": 120000,
            "iterations": 15000,
            "peak_vram_source": "process",
            "curve": [
                {"step": 5000, "psnr_db": 23.9, "ssim": 0.84, "gaussians": 9e4, "seconds": 9}
            ],
        },
        2600.0,
    ),
    "compress": ({"gaussians_out": 110000, "spz_bytes": 3 * 1024 * 1024}, None),
}


def write_manifests(scan: Path, failing: str | None = None) -> None:
    for stage, (metrics, peak) in METRICS.items():
        (scan / stage).mkdir(parents=True, exist_ok=True)
        if stage == failing:
            m = manifest(stage, {}, "quality_insufficient", error_code="sfm.too_few_registered")
            (scan / stage / MANIFEST_NAME).write_text(m.model_dump_json())
            return
        m = manifest(stage, metrics, peak=peak)
        (scan / stage / MANIFEST_NAME).write_text(m.model_dump_json())


def config() -> bench.BenchConfig:
    return load_config(ROOT / CONFIG_DEFAULT, None)


def quality() -> bench.Quality:
    return config().quality


# ---------- room list ----------


def test_shared_room_list_holds_only_released_clips() -> None:
    """Given tests/bench/bench.yaml, When it is loaded, Then every clip lies in data/samples/
    (released recordings, CLAUDE.md rule 3) and the Q thresholds match docs/architektur.md."""
    config = load_config(ROOT / CONFIG_DEFAULT, None)

    assert config.rooms and all(r.clip.startswith("data/samples/") for r in config.rooms)
    q = config.quality
    assert (q.q1_max_minutes_60m2, q.q2_max_peak_vram_mib, q.q3_min_registration_ratio) == (
        60,
        5632,
        0.9,
    )
    assert (q.q4_max_scale_error_pct, q.q5_min_top3_ratio, q.q6_max_search_seconds) == (3, 0.7, 3)
    assert q.q7_max_gaussians == 1_500_000


def test_private_room_list_is_gitignored() -> None:
    """Given the path of the private room list, When git checks it, Then it is ignored
    (PM condition 1: private recordings and their names never reach the public repo)."""
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", LOCAL_ROOMS_DEFAULT], check=False
    )
    assert proc.returncode == 0


def test_local_rooms_are_added_and_ids_must_be_unique(tmp_path: Path) -> None:
    """Given a local list with one private room and one id that already exists
    When the config is loaded
    Then the duplicate is refused naming only the id; without it the room is added."""
    local = tmp_path / "rooms.local.yaml"
    room = {"id": "kueche-1", "category": "spiegel", "clip": f"/private/{PRIVATE_CLIP}"}
    local.write_text(yaml.safe_dump({"rooms": [room, {**room, "id": "kurz"}]}))

    with pytest.raises(BenchError, match="kurz") as caught:
        load_config(ROOT / CONFIG_DEFAULT, local)
    assert PRIVATE_CLIP not in str(caught.value) and caught.value.code == "bench.room_failed"

    local.write_text(yaml.safe_dump({"rooms": [room]}))
    rooms = load_config(ROOT / CONFIG_DEFAULT, local).rooms
    assert [r.id for r in rooms][-1] == "kueche-1"


def test_invalid_local_list_does_not_quote_paths(tmp_path: Path) -> None:
    local = tmp_path / "rooms.local.yaml"
    local.write_text(
        yaml.safe_dump({"rooms": [{"id": "x", "category": "bad", "clip": PRIVATE_CLIP}]})
    )

    with pytest.raises(BenchError) as caught:
        load_config(ROOT / CONFIG_DEFAULT, local)

    assert PRIVATE_CLIP not in str(caught.value)


# ---------- GPU ----------


def test_busy_gpu_is_refused_with_its_catalog_code() -> None:
    """Given a 1 GiB compute process on the RTX 2070 SUPER (index 1) and a small browser
    process on the display GPU 0
    When the bench checks both
    Then GPU 1 raises bench.gpu_busy with the catalog cause, GPU 0 counts as free."""
    run = smi("00000000:02:00.0, 1028\n00000000:01:00.0, 159\n")

    with pytest.raises(BenchError) as caught:
        require_free_gpu(1, config(), run)

    assert caught.value.code == "bench.gpu_busy"
    assert str(caught.value) == error_catalog.cause("bench.gpu_busy")
    # GPU 0 drives the display: a browser with 159 MiB does not make it busy
    assert require_free_gpu(0, config(), run) == "NVIDIA GeForce GTX 1060 6GB"


def test_any_process_makes_a_non_display_gpu_busy() -> None:
    """Given an idle CUDA context (150 MiB) of the other project on the RTX 2070 SUPER
    When the bench checks GPU 1
    Then it is busy: only the display GPU ignores small desktop processes (review KAN-27)."""
    with pytest.raises(BenchError) as caught:
        require_free_gpu(1, config(), smi("00000000:02:00.0, 150\n"))

    assert caught.value.code == "bench.gpu_busy"


def test_missing_nvidia_smi_or_gpu_is_gpu_unavailable() -> None:
    def broken(args: list[str], _: dict[str, str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("nvidia-smi")

    with pytest.raises(BenchError) as no_smi:
        require_free_gpu(0, config(), broken)
    with pytest.raises(BenchError) as no_gpu:
        require_free_gpu(5, config(), smi())

    assert no_smi.value.code == no_gpu.value.code == "common.gpu_unavailable"


def test_bench_codes_are_documented() -> None:
    docs = (ROOT / "docs" / "fehlercodes.md").read_text(encoding="utf-8")
    assert "`bench.gpu_busy`" in docs and "`bench.room_failed`" in docs


# ---------- metrics (AC 1) ----------


def test_metrics_are_collected_from_the_manifests(tmp_path: Path) -> None:
    """Given the manifests of a complete run
    When the room is collected
    Then runtime per stage, peak VRAM, registration, PSNR/SSIM, Gaussians, SPZ size and the
    curve are read; scale error and search stay None (stages missing)."""
    write_manifests(tmp_path)

    result = collect(
        tmp_path,
        RoomResult(id="kurz", category="sample"),
        {"ingest": 5.0, "sfm": 40.0, "recon": 900.0, "compress": 3.0},
    )

    assert result.total_seconds == 948.0
    assert bench.peak_vram(result) == 2600.0
    assert (result.keyframes, result.registered, result.registration_ratio) == (30, 29, 0.9666)
    assert (result.psnr_db, result.ssim, result.iterations) == (24.5, 0.86, 15000)
    assert (result.gaussians_out, result.spz_mib) == (110000, 3.0)
    assert result.curve[0]["step"] == 5000
    assert result.scale_error_pct is None and result.search_top3_ratio is None


def test_scale_and_search_are_read_once_their_stages_write_them(tmp_path: Path) -> None:
    """Given a sfm manifest with scale_error_pct (KAN-37) and a search manifest (EP-07)
    When collected, Then Q-4, Q-5 and Q-6 are judged instead of n/a."""
    write_manifests(tmp_path)
    sfm = json.loads((tmp_path / "sfm" / MANIFEST_NAME).read_text())
    sfm["metrics"]["scale_error_pct"] = 1.8
    (tmp_path / "sfm" / MANIFEST_NAME).write_text(json.dumps(sfm))
    (tmp_path / "search").mkdir()
    search = manifest("search", {"top3_ratio": 0.75, "query_seconds": 1.2})
    (tmp_path / "search" / MANIFEST_NAME).write_text(search.model_dump_json())

    result = collect(tmp_path, RoomResult(id="kurz", category="sample", ok=True), {})
    verdicts = judge(result, quality())

    assert verdicts["Q-4"] == ("ok", "1.8 %")
    assert verdicts["Q-5"] == ("ok", "75%")
    assert verdicts["Q-6"] == ("ok", "1.2 s")


def test_quality_goals_and_the_q1_projection() -> None:
    """Given a 30 m² room measured in 35 min on a GPU as fast as the target (factor 1),
    2.6 GiB peak, 85 % registered, 1.6 M Gaussians
    When judged
    Then Q-1 projects 70 min for 60 m² (missed), Q-2 ok, Q-3 and Q-7 missed, Q-4..6 n/a."""
    result = RoomResult(
        id="raum-1",
        category="wohnung",
        area_m2=30.0,
        ok=True,
        total_seconds=35 * 60,
        registration_ratio=0.85,
        gaussians_out=1_600_000,
        stages={
            "sfm": bench.StageMeasure(status="ok", peak_vram_mib=900.0),
            "recon": bench.StageMeasure(status="ok", peak_vram_mib=2600.0),
        },
    )

    verdicts = judge(result, quality(), gpu_factor=1.0)

    assert verdicts["Q-1"] == ("verfehlt", "70 min")
    assert verdicts["Q-2"] == ("ok", "2600 MiB")
    assert verdicts["Q-3"][0] == "verfehlt" and verdicts["Q-7"][0] == "verfehlt"
    assert [verdicts[q][0] for q in ("Q-4", "Q-5", "Q-6")] == ["n/a"] * 3


def test_q1_is_not_projected_without_area_or_for_a_failed_room() -> None:
    no_area = RoomResult(id="kurz", category="sample", ok=True, total_seconds=100.0)
    failed = RoomResult(id="w", category="wohnung", area_m2=60.0, total_seconds=100.0)

    assert judge(no_area, quality(), 1.0)["Q-1"][0] == "n/a"
    assert judge(failed, quality(), 1.0)["Q-1"][0] == "n/a"


def test_q1_is_estimated_for_the_target_gpu_from_the_fp32_ratio() -> None:
    """Given a 60 m² apartment measured in 40 min on the GTX 1060 (4.4 TFLOPS)
    When judged for the RTX 2060 (6.5 TFLOPS)
    Then Q-1 estimates 27 min (AC PO KAN-41: projection with note); an unknown GPU gives n/a."""
    flat = RoomResult(id="w", category="wohnung", area_m2=60.0, ok=True, total_seconds=2400.0)
    factor = bench.target_factor("NVIDIA GeForce GTX 1060 6GB", config())

    assert factor is not None and round(factor, 3) == round(4.4 / 6.5, 3)
    assert judge(flat, quality(), factor)["Q-1"] == ("ok", "27 min")
    assert bench.target_factor("Unknown GPU", config()) is None
    assert judge(flat, quality(), None)["Q-1"][0] == "n/a"


def test_allocator_fallback_peak_does_not_count_for_q2(tmp_path: Path) -> None:
    """Given a recon manifest whose peak comes from the allocator (nvidia-smi missed the
    process, CUDA context missing: too low)
    When collected and judged
    Then Q-2 is n/a instead of a wrong ok (review KAN-27)."""
    write_manifests(tmp_path)
    recon = json.loads((tmp_path / "recon" / MANIFEST_NAME).read_text())
    recon["metrics"]["peak_vram_source"] = "allocator"
    (tmp_path / "recon" / MANIFEST_NAME).write_text(json.dumps(recon))

    result = collect(tmp_path, RoomResult(id="kurz", category="sample", ok=True), {})

    assert bench.peak_vram(result) is None
    assert judge(result, quality())["Q-2"] == ("n/a", "n/a")


def test_gpu_lock_wait_is_not_counted_as_runtime(tmp_path: Path) -> None:
    """Given sfm waited 540 s for the GPU lock of its card (another job on the same GPU)
    When the room is collected with 594 s wall time for sfm
    Then sfm counts 54 s and the wait is kept separately."""
    write_manifests(tmp_path)
    sfm = json.loads((tmp_path / "sfm" / MANIFEST_NAME).read_text())
    sfm["metrics"]["gpu_lock_wait_s"] = 540.0
    (tmp_path / "sfm" / MANIFEST_NAME).write_text(json.dumps(sfm))

    result = collect(
        tmp_path, RoomResult(id="kurz", category="sample"), {"ingest": 4.0, "sfm": 594.0}
    )

    assert result.stages["sfm"].seconds == 54.0 and result.stages["sfm"].lock_wait_s == 540.0
    assert result.total_seconds == 58.0


# ---------- report (AC 2) ----------


def run_with(
    *rooms: RoomResult, started: datetime | None = None, gpu: str = "GTX 1060"
) -> BenchRun:
    when = started or datetime(2026, 12, 6, 10, tzinfo=UTC)
    return BenchRun(
        run_id=when.strftime("%Y%m%d-%H%M%S"),
        started=when,
        commit="abc1234",
        gpu_index=0,
        gpu_name=gpu,
        profile="low_vram_6gb",
        vram_limit_gb=5.0,
        rooms=list(rooms),
    )


def room(**values: Any) -> RoomResult:
    base: dict[str, Any] = {
        "id": "kueche-1",
        "category": "spiegel",
        "ok": True,
        "total_seconds": 1000.0,
        "keyframes": 40,
        "registered": 38,
        "registration_ratio": 0.95,
        "reproj_error_px": 0.7,
        "psnr_db": 24.0,
        "ssim": 0.85,
        "gaussians_out": 500000,
        "spz_mib": 12.5,
        "stages": {"recon": bench.StageMeasure(status="ok", seconds=900.0, peak_vram_mib=2700.0)},
    }
    return RoomResult(**{**base, **values})


def test_csv_has_one_row_per_room_with_n_a_for_missing_values() -> None:
    text = to_csv(run_with(room(), room(id="keller-1", category="keller", ok=False, psnr_db=None)))

    rows = text.strip().splitlines()
    header = rows[0].split(",")
    assert len(rows) == 3 and header[:3] == ["room", "category", "ok"]
    assert {"total_s", "peak_vram_mib", "psnr_db", "ssim", "scale_error_pct"} <= set(header)
    assert "search_top3_ratio" in header
    assert rows[2].split(",")[header.index("psnr_db")] == "n/a"


def test_report_compares_with_the_previous_run() -> None:
    """Given a previous run of the same room with 1100 s and 23.5 dB
    When the report is written
    Then it names that run and shows the differences (-100 s, +0.50 dB)."""
    previous = run_with(
        room(total_seconds=1100.0, psnr_db=23.5), started=datetime(2026, 12, 5, tzinfo=UTC)
    )

    report = to_markdown(run_with(room()), quality(), previous)

    assert f"Vergleich mit Lauf {previous.run_id}" in report
    assert "1000 (-100)" in report and "24.00 (+0.50)" in report
    assert "nicht auf der Zielhardware RTX 2060" in report


def test_report_names_rooms_only_by_id_and_category(tmp_path: Path) -> None:
    """Given a private room whose clip has a telling file name
    When the report and CSV are written
    Then neither contains the file name or a path (PM condition 2)."""
    run = run_with(room())

    texts = to_markdown(run, quality(), None) + to_csv(run) + run.model_dump_json()

    assert PRIVATE_CLIP not in texts and "/private/" not in texts
    assert "kueche-1" in texts and "spiegel" in texts


def test_previous_run_must_match_profile_and_gpu(tmp_path: Path) -> None:
    """Given earlier runs on another GPU, on the same GPU, and a later one
    When the previous run is looked up
    Then the newest earlier run with the same profile and GPU is taken."""
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    for started, gpu in [
        (now - timedelta(days=2), "GTX 1060"),
        (now - timedelta(days=1), "RTX 2070 SUPER"),
        (now - timedelta(hours=1), "GTX 1060"),
        (now + timedelta(hours=1), "GTX 1060"),
    ]:
        other = run_with(room(), started=started, gpu=gpu)
        (tmp_path / other.run_id).mkdir()
        (tmp_path / other.run_id / "bench.json").write_text(other.model_dump_json())

    found = find_previous(tmp_path, run_with(room(), started=now))

    assert found is not None and found.started == now - timedelta(hours=1)


# ---------- the whole run with fake stages (AC 1, AC 2) ----------


def fake_cli(
    fail_stage: str | None = None,
) -> tuple[bench.Runner, list[tuple[list[str], dict[str, str]]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        calls.append((args, env))
        if args[:2] == ["scan", "create"]:
            (Path(args[args.index("--workspace") + 1]) / args[2]).mkdir(parents=True)
        elif args[0] in bench.STAGES:
            scan = Path(args[args.index("--scan") + 1])
            if args[0] == fail_stage:
                write_manifests(scan, fail_stage)
                return completed(code=20)
            if args[0] == "compress":
                write_manifests(scan)
        return completed()

    return cli, calls


def write_project(root: Path, room_ids: set[str]) -> Path:
    """``root`` with the shared config, reduced to ``room_ids``, and a (fake) sample clip."""
    (root / "tests" / "bench").mkdir(parents=True)
    config = yaml.safe_load((ROOT / CONFIG_DEFAULT).read_text(encoding="utf-8"))
    config["rooms"] = [r for r in config["rooms"] if r["id"] in room_ids]
    (root / CONFIG_DEFAULT).write_text(yaml.safe_dump(config), encoding="utf-8")
    clip = root / "data" / "samples" / "kurz.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"\0" * 4096)
    return root


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A root with the shared config (sample room ``kurz`` only) and a (fake) sample clip."""
    return write_project(tmp_path, {"kurz"})


def test_bench_run_writes_csv_and_report_and_passes_the_overrides(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given the sample room, a free GPU 1 and a curve request
    When `make bench GPU=1 EVAL_AT=5000,3000 ITERATIONS=6000` runs
    Then every stage runs with the splat overrides, bench.json/csv/report.md are written, the
    scans are removed (manifests kept) and the exit code is 0."""
    monkeypatch.setenv("DRONESCAN_GPU_DEVICE", "1")
    cli, calls = fake_cli()

    code = bench.main(
        ["--root", str(project), "--eval-at", "5000,3000", "--iterations", "6000"], cli, smi()
    )

    assert code == 0
    [run_dir] = (project / "workspace" / "bench").iterdir()
    assert {p.name for p in run_dir.iterdir()} == {
        "bench.json",
        "bench.csv",
        "report.md",
        "manifests",
    }
    stages = [(args[0], env) for args, env in calls if args[0] in bench.STAGES]
    assert [s for s, _ in stages] == list(bench.STAGES)
    env = stages[2][1]
    assert env["DRONESCAN_SPLAT__EVAL_AT"] == "[3000, 5000]"
    assert env["DRONESCAN_SPLAT__MAX_ITERATIONS"] == "6000"
    assert env["DRONESCAN_GPU__LOCK_TIMEOUT_S"] == "14400"  # wait for jobs on the other GPU
    run = BenchRun.model_validate_json((run_dir / "bench.json").read_text())
    assert run.gpu_name == "RTX 2070 SUPER" and run.rooms[0].ok
    assert (run_dir / "manifests" / "kurz" / "sfm.json").is_file()
    assert "Trainingskurve" in (run_dir / "report.md").read_text()


def test_failed_stage_is_reported_and_the_exit_code_is_1(project: Path) -> None:
    cli, _ = fake_cli(fail_stage="sfm")

    code = bench.main(["--root", str(project)], cli, smi())

    assert code == 1
    [run_dir] = (project / "workspace" / "bench").iterdir()
    run = BenchRun.model_validate_json((run_dir / "bench.json").read_text())
    assert run.rooms[0].failed_stage == "sfm"
    assert run.rooms[0].error_code == "sfm.too_few_registered"
    assert "Fehler in sfm" in (run_dir / "report.md").read_text()


def test_busy_gpu_stops_before_any_stage(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli, calls = fake_cli()

    code = bench.main(["--root", str(project)], cli, smi("00000000:01:00.0, 2600\n"))

    assert code == 1 and calls == []
    assert "bench.gpu_busy" in capsys.readouterr().err


def test_logs_name_no_clip_path(project: Path, tmp_path: Path) -> None:
    """Given a private room with a telling clip name, When the bench runs,
    Then the structured logs contain the room id but not the file name."""
    private = tmp_path / PRIVATE_CLIP
    private.write_bytes(b"\0" * 4096)
    local = tmp_path / "rooms.local.yaml"
    local.write_text(
        yaml.safe_dump({"rooms": [{"id": "kueche-1", "category": "spiegel", "clip": str(private)}]})
    )
    cli, _ = fake_cli()

    with structlog.testing.capture_logs() as events:
        bench.main(
            ["--root", str(project), "--local", str(local), "--rooms", "kueche-1"], cli, smi()
        )

    text = json.dumps(events, default=str)
    assert "kueche-1" in text and PRIVATE_CLIP not in text


def test_unknown_room_id_is_refused(project: Path) -> None:
    cli, calls = fake_cli()
    assert bench.main(["--root", str(project), "--rooms", "gibtsnicht"], cli, smi()) == 1
    assert calls == []


def test_room_model_rejects_unknown_categories() -> None:
    with pytest.raises(ValueError):
        Room.model_validate({"id": "a", "category": "garage", "clip": "x.mp4"})


def test_longest_gpu_model_name_wins() -> None:
    """Given entries for "RTX 2070" and "RTX 2070 SUPER", When the factor of an RTX 2070 SUPER
    is looked up, Then the SUPER value is taken (review KAN-27)."""
    cfg = config().model_copy(
        update={"gpu_fp32_tflops": {"RTX 2070": 7.5, "RTX 2070 SUPER": 9.1, "RTX 2060": 6.5}}
    )

    factor = bench.target_factor("NVIDIA GeForce RTX 2070 SUPER", cfg)

    assert factor is not None and round(factor, 3) == round(9.1 / 6.5, 3)


def test_previous_run_must_match_iterations_and_config_version(tmp_path: Path) -> None:
    """Given earlier runs on the same GPU with another iteration override or config version
    When the previous run is looked up
    Then neither is compared (their numbers are not comparable)."""
    now = datetime(2026, 12, 6, 12, tzinfo=UTC)
    for hours, update in [(3, {"iterations": 5000}), (2, {"config_version": 1})]:
        other = run_with(room(), started=now - timedelta(hours=hours)).model_copy(update=update)
        (tmp_path / other.run_id).mkdir()
        (tmp_path / other.run_id / "bench.json").write_text(other.model_dump_json())

    assert find_previous(tmp_path, run_with(room(), started=now)) is None


def test_report_lists_the_hints_of_a_failed_stage() -> None:
    failed = room(
        ok=False,
        failed_stage="sfm",
        error_code="sfm.too_few_registered",
        stages={
            "sfm": bench.StageMeasure(
                status="quality_insufficient", hints=["Abhilfe: langsamer filmen."]
            )
        },
    )

    report = to_markdown(run_with(failed), quality(), None)

    assert "## Hinweise der fehlgeschlagenen Stufen" in report
    assert "kueche-1: Abhilfe: langsamer filmen." in report


def test_kept_manifests_drop_their_inputs(tmp_path: Path) -> None:
    """Given manifests whose inputs name files inside the scan
    When they are kept after the room
    Then the copies have no inputs (PM condition 2: no file names), the metrics stay."""
    write_manifests(tmp_path / "scan")
    sfm = json.loads((tmp_path / "scan" / "sfm" / MANIFEST_NAME).read_text())
    sfm["inputs"] = {f"flights/f01/{PRIVATE_CLIP}": "abc"}
    (tmp_path / "scan" / "sfm" / MANIFEST_NAME).write_text(json.dumps(sfm))

    bench.keep_manifests(tmp_path / "scan", tmp_path / "kept")

    kept = (tmp_path / "kept" / "sfm.json").read_text()
    assert PRIVATE_CLIP not in kept and json.loads(kept)["metrics"]["points"] == 8752


def test_two_runs_in_the_same_second_get_their_own_folders(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = datetime(2026, 12, 6, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return frozen

    monkeypatch.setattr(bench, "datetime", Clock)
    cli, _ = fake_cli()

    bench.main(["--root", str(project)], cli, smi())
    bench.main(["--root", str(project)], cli, smi())

    names = sorted(p.name for p in (project / "workspace" / "bench").iterdir())
    assert names == ["20261206-120000", "20261206-120000-2"]


# ---------- KAN-93: accuracy of the remaining time ----------


def test_progress_recorder_keeps_each_new_state_with_its_time(tmp_path: Path) -> None:
    """Given a stage that writes its progress file while it runs
    When the bench records it
    Then every new state is kept once, with the seconds since the stage start; numbers only."""
    path = progress_file(tmp_path / "recon")
    with bench.ProgressRecorder(path, interval_s=0.02) as recorder:
        for done in (100, 200):
            write_progress(path, "train", done, 1000)
            deadline = datetime.now(UTC) + timedelta(seconds=5)
            while (not recorder.samples or recorder.samples[-1].done != done) and (
                datetime.now(UTC) < deadline
            ):
                time.sleep(0.005)
    assert [(s.phase, s.done, s.total) for s in recorder.samples] == [
        ("train", 100, 1000),
        ("train", 200, 1000),
    ]
    assert recorder.samples[0].t <= recorder.samples[1].t


def test_report_shows_the_accuracy_of_the_remaining_time() -> None:
    """Given a room whose replayed remaining time was off by at most 12 % (AC 4: in the bench
    report), Then the report has the section with the value and the target ±25 %."""
    trace = EtaTrace(profile="low_vram_6gb", gpu="GTX 1060", video_s=30, iterations=100, stages=[])
    report = to_markdown(run_with(room(eta_trace=trace, eta_max_deviation=0.12)), quality(), None)
    assert "## Restzeit-Genauigkeit (KAN-93)" in report
    assert "| kueche-1 | 12% | ✅ |" in report and "±25%" in report


def test_eta_trace_of_a_room_takes_flights_keyframes_and_stage_times(tmp_path: Path) -> None:
    """Given a finished room (30 s video, 64 keyframes, 15 000 iterations)
    Then its trace for the replay holds these numbers and the measured stage times."""
    scan = write_scan(tmp_path, "kurz", flight(1, 30))
    write_manifest(scan, "ingest", 10, metrics={"keyframes": 64})
    result = room(
        iterations=15000,
        stages={
            s: bench.StageMeasure(status="ok", seconds=10.0 * (i + 1))
            for i, s in enumerate(bench.STAGES)
        },
    )
    traces = [StageTrace(stage=s, seconds=0.0) for s in bench.STAGES]

    trace = bench.eta_trace(scan, result, "low_vram_6gb", traces)

    assert trace is not None
    assert (trace.video_s, trace.keyframes, trace.iterations) == (30.0, 64, 15000)
    assert [s.seconds for s in trace.stages] == [10.0, 20.0, 30.0, 40.0]
    assert bench.eta_accuracy(trace) is not None


# ---------- capture quality ampel (KAN-99) ----------


def test_quality_ampel_is_collected_per_room(tmp_path: Path) -> None:
    """Given a red scan processed anyway, with two flights of different texture and turning,
    When the room is collected,
    Then the ampel, the acceptance and the worst share of each problem are read (numbers only).
    """
    write_manifests(tmp_path)
    ampel = {"overall": "rot", "flights": {"f01": "gelb", "f02": "rot"}, "hints": []}
    ingest = manifest("ingest", {"quality": {**ampel, "accepted": True}})
    (tmp_path / "ingest" / MANIFEST_NAME).write_text(ingest.model_dump_json())
    for flight_id, texture, turning in (("f01", 0.1, 0.4), ("f02", 0.35, 0.05)):
        (tmp_path / "ingest" / flight_id).mkdir()
        criteria = {"texture": {"value": texture}, "turning": {"value": turning}}
        (tmp_path / "ingest" / flight_id / "quality.json").write_text(json.dumps(criteria))

    result = collect(tmp_path, RoomResult(id="privat-2", category="treppenhaus"), {})

    assert (result.quality, result.quality_accepted) == ("rot", True)
    assert (result.weak_texture_ratio, result.fast_turn_ratio) == (0.35, 0.4)


def test_report_shows_the_ampel_per_room() -> None:
    """Given rooms with a red (accepted), a green and an unknown ampel,
    When the report is written,
    Then a table shows ampel, shares and whether the room was processed despite red.
    """
    run = run_with(
        room(id="privat-2", quality="rot", quality_accepted=True, weak_texture_ratio=0.2),
        room(id="kurz", quality="grün", weak_texture_ratio=0.0, fast_turn_ratio=0.0),
        room(id="alt"),
    )

    report = to_markdown(run, quality(), None)

    assert "## Aufnahmequalität (ingest, KAN-99)" in report
    assert "| privat-2 | rot | 20% | n/a | ja |" in report
    assert "| kurz | grün | 0% | 0% | nein |" in report
    assert "| alt | n/a | n/a | n/a | n/a |" in report
    assert "quality_accepted" in to_csv(run).splitlines()[0]


def test_bench_processes_red_rooms_anyway(project: Path) -> None:
    """Given the sample room, When the bench runs, Then ingest gets --accept-quality (a red
    ampel must not hide the measurements of sfm, recon and compress), the other stages not."""
    cli, calls = fake_cli()

    bench.main(["--root", str(project)], cli, smi())

    flags = {args[0]: "--accept-quality" in args for args, _ in calls if args[0] in bench.STAGES}
    assert flags == {"ingest": True, "sfm": False, "recon": False, "compress": False}


# ---------- several flights (KAN-103) ----------


def test_sample_room_in_three_flights_forces_sequential_matching() -> None:
    """Given the shared room list, Then ``kurz-3`` cuts kurz.mp4 into 3 flights and forces
    sequential matching below its 30 keyframes, so sfm matches the pairs between the flights
    (KAN-103 AC 2: kurz.mp4 in 3 parts in the bench report)."""
    config = load_config(ROOT / CONFIG_DEFAULT, None)
    [room3] = [r for r in config.rooms if r.id == "kurz-3"]
    assert (room3.clip, room3.parts) == ("data/samples/kurz.mp4", 3)
    assert int(room3.sfm_overrides["exhaustive_max_keyframes"]) < 30
    env = bench.stage_environment(room3, [], None, 60)
    assert env["DRONESCAN_SFM__EXHAUSTIVE_MAX_KEYFRAMES"] == "20"


def test_room_parts_are_limited() -> None:
    base = {"id": "a", "category": "sample", "clip": "data/samples/kurz.mp4"}
    assert Room.model_validate(base).parts == 1
    with pytest.raises(ValueError):
        Room.model_validate({**base, "parts": 0})


def test_clip_is_cut_into_flights_of_equal_length(tmp_path: Path, require_ffmpeg: None) -> None:  # noqa: F811
    """Given a synthetic 3 s video, When it is cut into 3 parts,
    Then there are 3 videos of about 1 s each."""
    clip = tmp_path / "test.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=160x120:rate=10"]
        + ["-c:v", "mpeg4", str(clip)],
        check=True,
    )

    parts = bench.split_clip(clip, 3, tmp_path / "teile")

    assert [p.name for p in parts] == ["teil1.mp4", "teil2.mp4", "teil3.mp4"]
    for part in parts:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
            + [str(part)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert float(probe.stdout) == pytest.approx(1.0, abs=0.15)


def test_unreadable_clip_gives_no_parts(tmp_path: Path, require_ffmpeg: None) -> None:  # noqa: F811
    clip = tmp_path / "kaputt.mp4"
    clip.write_bytes(b"\0" * 4096)
    assert bench.split_clip(clip, 3, tmp_path / "teile") == []


def fake_ffmpeg(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """ffprobe reports 15 s; ffmpeg writes its output file."""
    if args[0] == "ffprobe":
        return completed("15.0\n")
    Path(args[-1]).write_bytes(b"\0" * 4096)
    return completed()


def test_room_in_three_parts_adds_three_flights_and_records_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given the room kurz-3, When the bench runs (fake stages and ffmpeg),
    Then three flights are added, the sfm overrides reach the stages, and the trace holds
    the flight lengths and the overrides for the replay."""
    root = write_project(tmp_path, {"kurz-3"})
    monkeypatch.setattr(bench, "_run", fake_ffmpeg)
    cli, calls = fake_cli()

    bench.main(["--root", str(root)], cli, smi())

    added = [args for args, _ in calls if args[:2] == ["flight", "add"]]
    assert [Path(args[3]).name for args in added] == ["teil1.mp4", "teil2.mp4", "teil3.mp4"]
    sfm_env = next(env for args, env in calls if args[0] == "sfm")
    assert sfm_env["DRONESCAN_SFM__EXHAUSTIVE_MAX_KEYFRAMES"] == "20"


def test_failed_split_fails_the_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_project(tmp_path, {"kurz-3"})
    monkeypatch.setattr(bench, "_run", lambda args, env: completed("", 1))
    cli, calls = fake_cli()

    assert bench.main(["--root", str(root)], cli, smi()) == 1

    [run_dir] = (root / "workspace" / "bench").iterdir()
    run = BenchRun.model_validate_json((run_dir / "bench.json").read_text())
    assert (run.rooms[0].failed_stage, run.rooms[0].error_code) == ("clip", "bench.room_failed")
    assert not [args for args, _ in calls if args[0] in bench.STAGES]


def test_eta_trace_of_three_flights_holds_their_lengths_and_the_overrides(tmp_path: Path) -> None:
    """Given a finished room of three flights with forced sequential matching,
    Then its trace holds the flight lengths and the sfm overrides, and the replay as well as
    the sfm start estimate use them (sequential pairs plus the pairs between flights)."""
    scan = write_scan(tmp_path, "kurz-3", flight(1, 5), flight(2, 5), flight(3, 5))
    write_manifest(scan, "ingest", 10, metrics={"keyframes": 30})
    result = room(
        id="kurz-3",
        iterations=15000,
        stages={s: bench.StageMeasure(status="ok", seconds=50.0) for s in bench.STAGES},
    )
    traces = [StageTrace(stage=s, seconds=0.0) for s in bench.STAGES]

    trace = bench.eta_trace(scan, result, "low_vram_6gb", traces, {"exhaustive_max_keyframes": 20})

    assert trace is not None
    assert trace.flights_s == [5.0, 5.0, 5.0] and trace.video_s == 15.0
    assert trace.overrides == {"sfm": {"exhaustive_max_keyframes": 20}}
    assert bench.eta_accuracy(trace) is not None
    sfm = load_settings("low_vram_6gb").server.eta["sfm"]
    # sequential: 30 x 10 pairs; between 3 flights of 10 keyframes: 3 x 10 x 10 pairs
    expected = sfm.fixed_s + sfm.per_keyframe_s * 30 + sfm.per_pair_s * (300 + 300)
    assert bench.sfm_estimate(trace) == pytest.approx(expected, abs=0.1)
    single = trace.model_copy(update={"flights_s": [], "overrides": {}})
    assert bench.sfm_estimate(single) == pytest.approx(
        sfm.fixed_s + sfm.per_keyframe_s * 30 + sfm.per_pair_s * 435, abs=0.1
    )


def test_report_compares_the_sfm_start_estimate_with_the_measurement() -> None:
    """Given kurz-3 with sfm estimated at 55 s and measured at 50 s (KAN-103 acceptance),
    Then the report lists flights, pairs between flights, both times and +10 % within ±25 %."""
    trace = EtaTrace(
        profile="low_vram_6gb",
        gpu="GTX 1060",
        video_s=15,
        flights_s=[5, 5, 5],
        iterations=100,
        stages=[],
    )
    result = room(
        id="kurz-3",
        eta_trace=trace,
        eta_max_deviation=0.05,
        merge_pairs=300,
        sfm_estimate_s=55.0,
        stages={"sfm": bench.StageMeasure(status="ok", seconds=50.0)},
    )
    report = to_markdown(run_with(result), quality(), None)
    assert "| kurz-3 | 3 | 300 | 55 | 50 | +10% | ✅ |" in report


def test_split_without_ffmpeg_fails_only_the_room(tmp_path: Path) -> None:
    def missing(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(args[0])

    assert bench.split_clip(tmp_path / "a.mp4", 3, tmp_path / "teile", missing) == []


def test_invalid_overrides_of_a_trace_give_n_a() -> None:
    trace = EtaTrace(
        profile="low_vram_6gb",
        gpu=None,
        video_s=15,
        iterations=100,
        stages=[],
        overrides={"gibtsnicht": {"a": 1}},
    )
    assert bench.eta_accuracy(trace) is None and bench.sfm_estimate(trace) is None


def test_report_shows_n_a_without_sfm_measurement() -> None:
    trace = EtaTrace(profile="low_vram_6gb", gpu=None, video_s=15, iterations=100, stages=[])
    report = to_markdown(run_with(room(id="kurz", eta_trace=trace)), quality(), None)
    assert "| kurz | 1 | n/a | n/a | n/a | n/a | ❌ |" in report
