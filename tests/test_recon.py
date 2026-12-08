# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage `recon` (recon.splat): Gaussian splatting in the 6 GB profile (KAN-41, US-026).

CPU tests replace `docker`, `ffmpeg` and `nvidia-smi` by small scripts; the trainer itself is
tested in the worker-test container (tests/test_recon_gpu.py). Private clips are never used.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import struct
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml
from numpy.typing import NDArray
from typer.testing import CliRunner

from dronescan.cli import app
from dronescan.common.config import Settings, load_settings
from dronescan.common.progress import StageProgress, progress_file, read_progress
from dronescan.common.stage import (
    GPU_OOM_HINT,
    RAM_OOM_HINT,
    ExitCode,
    Manifest,
    StageResult,
    run_stage,
)
from dronescan.recon.job import SceneVariant, TrainJob, TrainResult, VariantEvaluation
from dronescan.recon.scene import (
    SceneError,
    View,
    read_ply_header,
    read_scene,
    split_holdout,
    write_ply,
)
from dronescan.recon.stage import OOM_RETRY_WARNING, ReconStage
from dronescan.recon.worker import WORKER_IMAGE, ContainerVramSampler, docker_image_id
from dronescan.sfm.colmap import COLMAP_IMAGE
from tests.synthetic_room import ROOM, views, write_jpegs
from tests.test_sfm import MAX_PROCESS_MIB, make_scan

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()

# ---------- scans ----------


def write_sfm(scan_dir: Path, images: int) -> None:
    """sfm/ after a successful run: manifest and the largest model as COLMAP text."""
    now = datetime.now(UTC)
    manifest = Manifest(
        stage="sfm",
        version="2",
        profile="low_vram_6gb",
        inputs={},
        params={},
        tools={},
        started=now,
        finished=now,
        peak_vram_mb=None,
        status="ok",
        exit_code=0,
    )
    sparse = scan_dir / "sfm" / "colmap" / "sparse" / "0"
    sparse.mkdir(parents=True)
    (scan_dir / "sfm" / "manifest.json").write_text(manifest.model_dump_json())
    rows = [f"{i} 1 0 0 0 0 0 {i} 1 f01/frames/{i:06d}.jpg\n\n" for i in range(1, images + 1)]
    (sparse / "images.txt").write_text("".join(rows))
    (sparse / "cameras.txt").write_text("1 SIMPLE_RADIAL 1600 900 1200 800 450 0.01\n")
    (sparse / "points3D.txt").write_text("1 0 0 5 10 20 30 0.5 1 0\n")


def make_recon_scan(tmp_path: Path, images: int = 10) -> Path:
    scan = make_scan(tmp_path / "scan", images)
    write_sfm(scan, images)
    return scan


def recon(scan: Path, settings: Settings | None = None, force: bool = False) -> StageResult:
    return run_stage(ReconStage(), scan, settings or load_settings(), force=force)


def with_splat(**values: Any) -> Settings:
    settings = load_settings()
    return settings.model_copy(update={"splat": settings.splat.model_copy(update=values)})


# ---------- fake tools ----------

FAKE_DOCKER = """#!{python}
import csv, json, sys, time
from pathlib import Path

state = Path({state!r})
args = sys.argv[1:]
if args[0] == "top":  # polled by the VRAM sampler while the trainer runs: no shared state
    print("PID")
    print("4242")
    sys.exit(0)
config = json.loads((state / "config.json").read_text())
with (state / "calls.jsonl").open("a") as handle:
    handle.write(json.dumps(args) + "\\n")
if args[0] == "image":
    if args[-1] in config["missing_images"]:
        sys.exit("No such image")
    print("sha256:" + args[-1])
    sys.exit(0)
if args[0] == "kill":
    sys.exit(0)

mounts = {{}}
for flag, value in zip(args, args[1:]):
    if flag == "--mount":
        fields = dict(f.partition("=")[::2] for f in next(csv.reader([value])))
        mounts[fields["target"]] = Path(fields["source"])
recon = mounts["/recon"]


def host(path):
    return recon / path.removeprefix("/recon/")


if {colmap!r} in args:
    position = args.index("colmap", args.index({colmap!r}))
    command = args[position + 1]
    options = dict(zip(args[position + 2 :: 2], args[position + 3 :: 2]))
    if command == "image_undistorter":
        out = host(options["--output_path"])
        edge = int(options["--max_image_size"])
        width, height = edge, edge * 9 // 16
        names = [
            line.split()[9]
            for line in (mounts["/sparse"] / "images.txt").read_text().splitlines()
            if line.strip()
        ]
        for name in names:
            image = out / "images" / name
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_text(f"{{width}} {{height}}")
        sparse = out / "sparse"
        sparse.mkdir(parents=True)
        rows = "".join(f"{{i}} 1 0 0 0 0 0 0 1 {{n}}\\n\\n" for i, n in enumerate(names, 1))
        (sparse / "images.txt").write_text(rows)
        f = width * 0.8
        (sparse / "cameras.txt").write_text(f"1 PINHOLE {{width}} {{height}} {{f}} {{f}} 1 1\\n")
        (sparse / "points3D.txt").write_text("1 0 0 5 10 20 30 0.5 1 0\\n2 1 0 5 1 2 3 0.5 2 0\\n")
    sys.exit(0)

# worker: ... python -m dronescan.recon.train --scene S --raw R --job J --out O
tail = args[args.index("-m") + 2 :]
options = dict(zip(tail[::2], tail[1::2]))
job = json.loads(host(options["--job"]).read_text())
attempts = config["attempts"]
code, result = attempts.pop(0) if attempts else (0, {{}})
tmp = state / "config.json.tmp"
tmp.write_text(json.dumps(config))
tmp.replace(state / "config.json")
raws = sorted(p.name for p in host(options["--raw"]).rglob("*.rgb"))
with (state / "jobs.jsonl").open("a") as handle:
    handle.write(json.dumps({{"job": job, "raws": raws}}) + "\\n")
if result is None:
    sys.exit(code)
if "stderr" in result:  # `docker run` itself failed with this message
    print(result["stderr"], file=sys.stderr)
    sys.exit(code)
if "hang_s" in result:
    time.sleep(result.pop("hang_s"))
out = host(options["--out"])
out.mkdir(parents=True)
metrics = {{
    "ok": code == 0, "vram_limit_gb": job["vram_limit_gb"], "iterations": job["iterations"],
    "max_gaussians": job["max_gaussians"], "image_edge_px": job["max_image_edge_px"],
    "packed": job["packed"], "images_train": 8, "images_holdout": 2, "gaussians": 1000,
    "psnr_db": 25.5, "ssim": 0.88, "train_psnr_db": 28.0, "train_seconds": 12.0,
    "seconds_per_iteration": 0.01, "peak_allocated_mib": 900.0, "peak_reserved_mib": 1000.0,
    "device": "Fake GPU", "capability": [6, 1],
}}
metrics.update(result)
(out / "metrics.json").write_text(json.dumps(metrics))
if code == 0:
    (out / "scene.ply").write_text("ply")
sys.exit(code)
"""

FAKE_FFMPEG = """#!{python}
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["-version"]:
    print("ffmpeg version 7.1-fake")
    sys.exit(0)
width, height = map(int, Path(args[args.index("-i") + 1]).read_text().split())
Path(args[-1]).write_bytes(bytes(width * height * 3))
"""

FAKE_NVIDIA_SMI = """#!{python}
import sys
assert sys.argv[1:3] == ["-i", "0"]
assert "--query-compute-apps=pid,used_memory" in sys.argv
print("1, 9000")
print("4242, {mib}")
print("4242, [N/A]")
"""


class FakeDocker:
    def __init__(self, directory: Path) -> None:
        self.state = directory
        self.config: dict[str, Any] = {"missing_images": [], "attempts": []}
        self.save()

    def save(self) -> None:
        (self.state / "config.json").write_text(json.dumps(self.config))

    def trainer(self, *attempts: tuple[int, dict[str, Any] | None]) -> None:
        """Exit code and metrics.json overrides per trainer run (None: no metrics.json)."""
        self.config["attempts"] = [list(attempt) for attempt in attempts]
        self.save()

    def missing(self, image: str) -> None:
        self.config["missing_images"].append(image)
        self.save()

    def calls(self, kind: str = "run") -> list[list[str]]:
        path = self.state / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [call for call in map(json.loads, lines) if call[0] == kind]

    def worker_calls(self) -> list[list[str]]:
        return [call for call in self.calls() if WORKER_IMAGE in call]

    def colmap_commands(self) -> list[str]:
        return [
            c[c.index("colmap", c.index(COLMAP_IMAGE)) + 1]
            for c in self.calls()
            if COLMAP_IMAGE in c
        ]

    def jobs(self) -> list[dict[str, Any]]:
        path = self.state / "jobs.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    directory = tmp_path / "fake"
    directory.mkdir()
    scripts = {
        "docker": FAKE_DOCKER.format(
            python=sys.executable, state=str(directory), colmap=COLMAP_IMAGE
        ),
        "ffmpeg": FAKE_FFMPEG.format(python=sys.executable),
        "nvidia-smi": FAKE_NVIDIA_SMI.format(python=sys.executable, mib=2345),
    }
    for name, text in scripts.items():
        script = directory / name
        script.write_text(text)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")
    return FakeDocker(directory)


@pytest.fixture
def scan(tmp_path: Path) -> Path:
    return make_recon_scan(tmp_path)


# ---------- AC 1/2: training in the 6 GB profile, metrics ----------


def test_stage_undistorts_trains_and_reports_psnr_ssim(scan: Path, docker: FakeDocker) -> None:
    """Given a scan with poses from `sfm`,
    When the stage runs in the low_vram_6gb profile,
    Then COLMAP undistorts to 1200 px, the trainer gets every registered frame as raw RGB and
    the profile values (MCMC cap 1.5 M, 15 000 iterations, every 8th frame held out, 5.0 GiB
    limit), and the splat, metrics.json and PSNR/SSIM in the manifest are written.
    """
    result = recon(scan)

    assert result.exit_code is ExitCode.OK, result.manifest.error
    assert docker.colmap_commands() == ["image_undistorter"]
    undistort = docker.calls()[0]
    assert undistort[undistort.index("--max_image_size") + 1] == "1200"
    [run] = docker.jobs()
    assert run["raws"] == [f"{n:06d}.jpg.rgb" for n in range(1, 11)]
    assert TrainJob.model_validate(run["job"]) == TrainJob(
        profile="low_vram_6gb",
        vram_limit_gb=5.0,
        iterations=15000,
        max_gaussians=1_500_000,
        max_image_edge_px=1200,
        sh_degree=3,
        holdout_every=8,
    )
    splat = scan / "recon" / "splat"
    assert {p.name for p in splat.iterdir()} == {"scene.ply", "metrics.json"}
    metrics = result.manifest.metrics
    assert metrics["psnr_db"] == 25.5 and metrics["ssim"] == 0.88
    assert metrics["images"] == 10 and metrics["images_holdout"] == 2  # frames 0 and 8
    assert metrics["oom_retry"] is False
    assert json.loads((splat / "metrics.json").read_text())["psnr_db"] == 25.5


def test_peak_vram_is_the_container_process_including_context(
    scan: Path, docker: FakeDocker
) -> None:
    """Given nvidia-smi reports 2345 MiB for the trainer's process (host PID of the container)
    and 9000 MiB for an unrelated process,
    When the stage runs,
    Then peak_vram_mb is the trainer's process total, not the allocator peak or other processes.
    """
    result = recon(scan)

    assert result.manifest.peak_vram_mb == 2345.0
    assert result.manifest.metrics["peak_vram_source"] == "process"


def test_peak_falls_back_to_allocator_with_a_warning(
    scan: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given nvidia-smi does not see the trainer's process,
    When the stage runs,
    Then peak_vram_mb is the allocator peak, marked as source "allocator" with a warning, so
    it is never reported as the total incl. CUDA context.
    """
    (docker.state / "nvidia-smi").write_text(f"#!{sys.executable}\nprint('1, 9000')\n")

    result = recon(scan)

    assert result.exit_code is ExitCode.OK
    assert result.manifest.peak_vram_mb == 1000.0  # peak_reserved_mib of the trainer
    assert result.manifest.metrics["peak_vram_source"] == "allocator"
    assert any("nvidia-smi" in warning for warning in result.manifest.warnings)


def test_decoded_and_undistorted_images_are_removed(scan: Path, docker: FakeDocker) -> None:
    """Given a finished run,
    When recon/ is inspected,
    Then no image content is left besides the splat (raw RGB, undistorted JPEGs); logs stay.
    """
    recon(scan)

    work = scan / "recon" / "work"
    assert not (work / "raw").exists() and not (work / "undistorted" / "images").exists()
    assert (work / "logs" / "train-1.log").is_file()


def test_trainer_container_is_offline_unprivileged_and_on_gpu_0(
    scan: Path, docker: FakeDocker
) -> None:
    """Given the default GPU device 0 (GTX 1060),
    When the trainer container starts,
    Then it has no network, runs as the calling user, sees only GPU 0, never pulls an image,
    and runs under the watchdog that ends it with the runner.
    """
    recon(scan)

    [call] = docker.worker_calls()
    assert call[call.index("--network") + 1] == "none"
    assert call[call.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert call[call.index("--gpus") + 1] == "device=0"
    assert call[call.index("--pull") + 1] == "never"
    assert call[call.index(WORKER_IMAGE) + 1 : call.index(WORKER_IMAGE) + 3] == ["sh", "-c"]
    assert call[-10:-8] == ["--scene", "/recon/undistorted/sparse"]
    assert call[-2:] == ["--progress", "/progress/progress.json"]  # remaining time (KAN-93)
    assert any(arg.endswith("target=/progress") for arg in call)


@pytest.mark.usefixtures("block_network")
def test_stage_runs_without_network(scan: Path, docker: FakeDocker) -> None:
    """Given a blocked network (CLAUDE.md rule 3, KAN-24),
    When the stage runs,
    Then it succeeds: the runner itself needs no network, the containers have none.
    """
    result = recon(scan)

    assert result.exit_code is ExitCode.OK, result.manifest.error


def test_valid_manifest_is_a_cache_hit_and_force_retrains(scan: Path, docker: FakeDocker) -> None:
    """Given a successful run,
    When the stage runs again without and with --force,
    Then it is skipped first and trains again with --force.
    """
    recon(scan)
    again = recon(scan)
    forced = recon(scan, force=True)

    assert again.skipped and not forced.skipped
    assert len(docker.jobs()) == 2


def test_changed_poses_invalidate_the_cache(scan: Path, docker: FakeDocker) -> None:
    """Given a successful run,
    When `sfm` produced a different model,
    Then the stage trains again.
    """
    recon(scan)
    points = scan / "sfm" / "colmap" / "sparse" / "0" / "points3D.txt"
    points.write_text(points.read_text() + "2 1 1 5 1 2 3 0.5 2 0\n")

    assert not recon(scan).skipped


# ---------- AC 3: OOM -> one retry with a smaller profile ----------


def test_oom_retries_once_with_smaller_values(scan: Path, docker: FakeDocker) -> None:
    """Given the trainer runs out of VRAM once,
    When the stage runs,
    Then it retries exactly once with the oom_retry values and packed rendering, succeeds and
    says so in a warning.
    """
    docker.trainer((30, {"error": "OutOfMemoryError: CUDA out of memory"}), (0, {}))

    result = recon(scan)

    assert result.exit_code is ExitCode.OK
    first, second = (TrainJob.model_validate(run["job"]) for run in docker.jobs())
    assert (first.max_gaussians, first.max_image_edge_px, first.packed) == (1_500_000, 1200, False)
    assert (second.max_gaussians, second.max_image_edge_px, second.packed) == (750_000, 960, True)
    assert result.manifest.metrics["oom_retry"] is True
    assert result.manifest.metrics["peak_vram_mib_attempts"] == [2345.0, 2345.0]
    assert result.manifest.warnings == [OOM_RETRY_WARNING.format(gaussians=750_000, edge=960)]
    assert (scan / "recon" / "splat" / "scene.ply").is_file()


def test_second_oom_ends_with_exit_30(scan: Path, docker: FakeDocker) -> None:
    """Given the trainer runs out of VRAM twice,
    When the stage runs,
    Then it stops after the one retry with exit 30 and the OOM hint.
    """
    docker.trainer((30, {"error": "OOM"}), (30, {"error": "OOM"}), (0, {}))

    result = recon(scan)

    assert result.exit_code is ExitCode.OOM
    assert len(docker.jobs()) == 2
    assert GPU_OOM_HINT in result.manifest.hints
    assert not (scan / "recon" / "splat" / "scene.ply").exists()


# ---------- failures ----------


def test_trainer_killed_by_the_kernel_is_exit_30_without_retry(
    scan: Path, docker: FakeDocker
) -> None:
    """Given the trainer container is killed with SIGKILL (137, host RAM out of memory),
    When the stage runs,
    Then it exits with 30 and the RAM hint; a smaller GPU profile would not help, no retry.
    """
    docker.trainer((137, None))

    result = recon(scan)

    assert result.exit_code is ExitCode.OOM
    assert RAM_OOM_HINT in result.manifest.hints
    assert len(docker.jobs()) == 1


def test_container_that_cannot_start_is_reported(scan: Path, docker: FakeDocker) -> None:
    """Given `docker run` itself fails (exit 125, e.g. no NVIDIA runtime),
    When the stage runs,
    Then it exits with 1 and the docker/GPU hints.
    """
    docker.trainer((125, None))

    result = recon(scan)

    assert result.exit_code is ExitCode.ERROR
    assert "Worker-Container" in (result.manifest.error or "")
    assert any("make docker-check" in hint for hint in result.manifest.hints)


GPU_RUNTIME_ERRORS = [
    "docker: Error response from daemon: failed to create task for container: OCI runtime "
    "create failed: nvidia-container-cli: initialization error: nvml error: "
    "driver/library version mismatch: unknown",
    'docker: Error response from daemon: could not select device driver "" with '
    "capabilities: [[gpu]].",
    "docker: Error response from daemon: failed to create the automatic CDI modifier: "
    "failed to initialize NVML: Driver/library version mismatch",
]


@pytest.mark.parametrize("stderr", GPU_RUNTIME_ERRORS)
def test_gpu_runtime_failure_is_reported_as_gpu_unavailable(
    scan: Path, docker: FakeDocker, stderr: str
) -> None:
    """Given `docker run` fails in the GPU runtime (exit 125, e.g. NVML mismatch after a driver
    update) although the images exist,
    When the stage runs,
    Then it reports common.gpu_unavailable with the driver hint, not a missing image.
    """
    docker.trainer((125, {"stderr": stderr}))

    result = recon(scan)

    assert result.exit_code is ExitCode.ERROR
    assert result.manifest.error_code == "common.gpu_unavailable"
    assert "fehlt" not in (result.manifest.error or "")
    assert any("nvidia-smi" in hint for hint in result.manifest.hints)
    assert any("neu starten" in hint for hint in result.manifest.hints)


def test_container_failure_with_unrelated_output_stays_image_unavailable(
    scan: Path, docker: FakeDocker
) -> None:
    """Given `docker run` fails (exit 125) with an output that is not about the GPU,
    When the stage runs,
    Then the old code recon.image_unavailable is kept.
    """
    docker.trainer((125, {"stderr": "docker: Error response from daemon: no space left"}))

    result = recon(scan)

    assert result.manifest.error_code == "recon.image_unavailable"


def test_missing_worker_image_is_reported_as_image_unavailable(
    scan: Path, docker: FakeDocker
) -> None:
    """Given a machine without the worker image,
    When the stage runs,
    Then it reports recon.image_unavailable, not a GPU problem.
    """
    docker.missing(WORKER_IMAGE)

    result = recon(scan)

    assert result.manifest.error_code == "recon.image_unavailable"
    assert "fehlt" in (result.manifest.error or "")


def test_hanging_trainer_is_stopped_after_the_timeout(scan: Path, docker: FakeDocker) -> None:
    """Given a trainer that does not finish within splat.timeout_s,
    When the stage runs,
    Then the container is killed (it holds the GPU lock) and the stage exits with 1 and a hint.
    """
    docker.trainer((0, {"hang_s": 30}))

    result = recon(scan, with_splat(timeout_s=2))

    assert result.exit_code is ExitCode.ERROR
    assert any("TIMEOUT_S" in hint for hint in result.manifest.hints)
    assert docker.calls("kill")


def test_vram_limit_is_part_of_the_cache_key(scan: Path, docker: FakeDocker) -> None:
    """Given a result trained under 5.0 GiB,
    When the limit is raised,
    Then the stage trains again (the limit decides about the OOM retry and its detail).
    """
    recon(scan)

    again = recon(scan, load_settings().model_copy(update={"vram_limit_gb": 6.0}))

    assert not again.skipped


def test_missing_poses_exit_10(tmp_path: Path, docker: FakeDocker) -> None:
    """Given a scan where `sfm` has not run,
    When the stage runs,
    Then it exits with 10 and no container is started.
    """
    scan = make_scan(tmp_path / "scan", 10)

    result = recon(scan)

    assert result.exit_code is ExitCode.INPUT_MISSING
    assert "sfm" in (result.manifest.error or "")
    assert docker.calls() == []


def test_trainer_error_is_reported_with_its_cause(scan: Path, docker: FakeDocker) -> None:
    """Given the trainer fails with an error that is not out-of-memory,
    When the stage runs,
    Then it exits with 1 and names the cause and the log directory; there is no retry.
    """
    docker.trainer((1, {"error": "ValueError: kaputt"}))

    result = recon(scan)

    assert result.exit_code is ExitCode.ERROR
    assert "ValueError: kaputt" in (result.manifest.error or "")
    assert any("recon/work/logs" in hint for hint in result.manifest.hints)
    assert len(docker.jobs()) == 1


def test_trainer_without_metrics_is_an_error(scan: Path, docker: FakeDocker) -> None:
    """Given the trainer dies before writing metrics.json,
    When the stage runs,
    Then it exits with 1 instead of reporting a splat.
    """
    docker.trainer((1, None))

    assert recon(scan).exit_code is ExitCode.ERROR


@pytest.mark.parametrize("image", [WORKER_IMAGE, COLMAP_IMAGE])
def test_missing_image_keeps_previous_result(scan: Path, docker: FakeDocker, image: str) -> None:
    """Given a previous splat and a missing worker or colmap image,
    When the stage runs with --force,
    Then it exits with 1 and a build hint before anything is removed.
    """
    recon(scan)
    docker.missing(image)

    result = recon(scan, force=True)

    assert result.exit_code is ExitCode.ERROR
    assert image in (result.manifest.error or "")
    assert any("docker compose build" in hint for hint in result.manifest.hints)
    assert (scan / "recon" / "splat" / "scene.ply").is_file()


def test_single_view_is_quality_insufficient(tmp_path: Path, docker: FakeDocker) -> None:
    """Given a model with one registered image,
    When the stage runs,
    Then it exits with 20 and hints, without training.
    """
    scan = make_recon_scan(tmp_path, images=1)

    result = recon(scan)

    assert result.exit_code is ExitCode.QUALITY_INSUFFICIENT
    assert result.manifest.hints
    assert docker.jobs() == []


def test_large_train_holdout_gap_warns(scan: Path, docker: FakeDocker) -> None:
    """Given training views 6 dB better than held-out views (spike-01: fragmented model),
    When the stage runs,
    Then it succeeds with a warning and a recording hint.
    """
    docker.trainer((0, {"psnr_db": 24.0, "train_psnr_db": 30.0}))

    result = recon(scan)

    assert result.exit_code is ExitCode.OK
    assert any("30.0 dB" in warning for warning in result.manifest.warnings)
    assert result.manifest.hints


def test_cli_command_uses_environment_overrides(
    scan: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given DRONESCAN_SPLAT__MAX_ITERATIONS=500 (as `make smoke` sets it),
    When `drone-scan recon --scan` runs,
    Then the trainer gets 500 iterations and the command exits with 0.
    """
    monkeypatch.setenv("DRONESCAN_SPLAT__MAX_ITERATIONS", "500")

    outcome = runner.invoke(app, ["recon", "--scan", str(scan)])

    assert outcome.exit_code == 0, outcome.output
    assert docker.jobs()[0]["job"]["iterations"] == 500


def test_worker_image_tag_matches_compose() -> None:
    """Given compose.yaml,
    When the stage starts the worker,
    Then it uses the same image tag as `docker compose build worker`, also as the default of
    `worker_image` (DRONESCAN_WORKER_IMAGE only for a bench of a branch build, KAN-96).
    """
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["services"]["worker"]["image"] == WORKER_IMAGE
    assert load_settings().worker_image == WORKER_IMAGE


def test_sampler_sums_only_the_containers_processes(
    docker: FakeDocker,
) -> None:
    """Given nvidia-smi lists the container's PID 4242 (twice, once without a value) and others,
    When the sampler takes a sample,
    Then only the container's memory counts.
    """
    sampler = ContainerVramSampler(0, "dronescan-worker-x")
    sampler._sample()

    assert sampler.peak == 2345.0


# ---------- scene and PLY (numpy) ----------


def test_view_scaling_keeps_the_principal_point_relative() -> None:
    """Given a 1600x900 PINHOLE view,
    When it is scaled to a 960 px longest edge,
    Then size, focal lengths and principal point scale by the same factor; smaller views stay.
    """
    view = View("a.jpg", (1, 0, 0, 0), (0, 0, 0), 1200, 1100, 800, 450, 1600, 900)

    scaled = view.scaled(960)

    assert (scaled.width, scaled.height) == (960, 540)
    assert (scaled.fx, scaled.fy, scaled.cx, scaled.cy) == pytest.approx((720, 660, 480, 270))
    assert view.scaled(2000) is view


def test_every_nth_view_is_held_out() -> None:
    """Given 17 views and holdout_every=8,
    When they are split,
    Then views 0, 8 and 16 are held out and the rest trains.
    """
    train, held_out = split_holdout(17, 8)

    assert held_out == [0, 8, 16]
    assert len(train) == 14 and not set(train) & set(held_out)


def test_scene_reader_rejects_distorted_cameras(tmp_path: Path) -> None:
    """Given a model with a SIMPLE_RADIAL camera (not undistorted),
    When it is read as training scene,
    Then a SceneError says so.
    """
    write_sfm(tmp_path, 2)

    with pytest.raises(SceneError, match="SIMPLE_RADIAL"):
        read_scene(tmp_path / "sfm" / "colmap" / "sparse" / "0")


def test_ply_has_the_3dgs_layout(tmp_path: Path) -> None:
    """Given 5 Gaussians with SH degree 1,
    When they are written as PLY,
    Then the header lists the 3DGS properties (9 rest coefficients, channel-major), the data
    has 5 records of float32 and quaternions are normalised.
    """
    rng = np.random.default_rng(0)
    count = 5
    sh_rest = rng.random((count, 3, 3), dtype=np.float32)
    path = tmp_path / "scene.ply"

    write_ply(
        path,
        means=rng.random((count, 3), dtype=np.float32),
        sh0=rng.random((count, 1, 3), dtype=np.float32),
        sh_rest=sh_rest,
        opacity_logits=rng.random(count, dtype=np.float32),
        log_scales=rng.random((count, 3), dtype=np.float32),
        quats_wxyz=np.full((count, 4), 2.0, dtype=np.float32),
    )

    vertices, names = read_ply_header(path)
    assert vertices == count
    assert names[:9] == ["x", "y", "z", "nx", "ny", "nz", "f_dc_0", "f_dc_1", "f_dc_2"]
    assert names[9:18] == [f"f_rest_{i}" for i in range(9)]
    assert names[18:] == ["opacity", "scale_0", "scale_1", "scale_2"] + [
        f"rot_{i}" for i in range(4)
    ]
    raw = path.read_bytes()
    body = raw[raw.index(b"end_header\n") + len(b"end_header\n") :]
    data = np.frombuffer(body, dtype="<f4").reshape(count, len(names))
    assert data[:, names.index("rot_0")] == pytest.approx(0.5)
    # channel-major: f_rest_0..2 are the red coefficients of the three rest bands
    assert data[0, 9:12] == pytest.approx(sh_rest[0, :, 0])


def test_binary_and_text_models_give_the_same_scene(tmp_path: Path) -> None:
    """Given the same undistorted model as COLMAP binary (as image_undistorter writes it) and text,
    When both are read,
    Then views (pose, intrinsics, size), points and colours are identical; 2D points and tracks
    are skipped correctly.
    """
    binary, text = tmp_path / "bin", tmp_path / "txt"
    binary.mkdir()
    text.mkdir()
    camera = (1, 1, 640, 360, 300.0, 301.0, 320.0, 180.0)
    (binary / "cameras.bin").write_bytes(struct.pack("<Q", 1) + struct.pack("<iiQQ4d", *camera))
    (text / "cameras.txt").write_text("1 PINHOLE 640 360 300 301 320 180\n")
    images = [(1, "f01/frames/000002.jpg", 0.5), (2, "f01/frames/000001.jpg", -0.25)]
    data = struct.pack("<Q", len(images))
    rows = ""
    for image_id, name, tx in images:
        pose = (0.9, 0.1, -0.2, 0.3, tx, 1.5, -2.0)
        data += struct.pack("<I7dI", image_id, *pose, 1) + name.encode() + b"\0"
        data += struct.pack("<Q", 2) + struct.pack("<2dq", 1.0, 2.0, 7) * 2
        rows += f"{image_id} {' '.join(map(str, pose))} 1 {name}\n1.0 2.0 7 1.0 2.0 7\n"
    (binary / "images.bin").write_bytes(data)
    (text / "images.txt").write_text(rows)
    points = [(7, 1.0, 2.0, 3.0, 10, 20, 30, 3), (9, -1.0, 0.5, 4.0, 200, 100, 0, 1)]
    data = struct.pack("<Q", len(points))
    rows = ""
    for point_id, x, y, z, r, g, b, track in points:
        data += struct.pack("<Q3d3BdQ", point_id, x, y, z, r, g, b, 0.5, track)
        data += struct.pack("<ii", 1, 0) * track
        rows += f"{point_id} {x} {y} {z} {r} {g} {b} 0.5" + " 1 0" * track + "\n"
    (binary / "points3D.bin").write_bytes(data)
    (text / "points3D.txt").write_text(rows)

    from_binary, from_text = read_scene(binary), read_scene(text)

    assert from_binary.views == from_text.views
    assert [view.name for view in from_binary.views] == [images[1][1], images[0][1]]
    assert (from_binary.views[0].fy, from_binary.views[0].height) == (301.0, 360)
    assert np.array_equal(from_binary.points, from_text.points)
    assert np.array_equal(from_binary.colors, from_text.colors)
    assert from_binary.colors[1].tolist() == pytest.approx([200 / 255, 100 / 255, 0.0])


# ---------- GPU (host): the real stage with the profile values (reviewer MAJOR 2) ----------


def _quat_wxyz(m: NDArray[np.float64]) -> tuple[float, float, float, float]:
    """Rotation matrix to unit quaternion (w, x, y, z), stable for all angles (Shepperd)."""
    trace = m[0, 0] + m[1, 1] + m[2, 2]
    if trace > 0:
        s = 2 * np.sqrt(trace + 1)
        q = (s / 4, (m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s)
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = 2 * np.sqrt(1 + m[0, 0] - m[1, 1] - m[2, 2])
        q = ((m[2, 1] - m[1, 2]) / s, s / 4, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s)
    elif m[1, 1] > m[2, 2]:
        s = 2 * np.sqrt(1 + m[1, 1] - m[0, 0] - m[2, 2])
        q = ((m[0, 2] - m[2, 0]) / s, (m[0, 1] + m[1, 0]) / s, s / 4, (m[1, 2] + m[2, 1]) / s)
    else:
        s = 2 * np.sqrt(1 + m[2, 2] - m[0, 0] - m[1, 1])
        q = ((m[1, 0] - m[0, 1]) / s, (m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, s / 4)
    w, x, y, z = (float(value) for value in q)
    return (w, x, y, z)


def write_room_scan(scan_dir: Path, frames: int, points: int, size: tuple[int, int]) -> None:
    """Scan with rendered views of the synthetic room and their exact poses as the sfm model.

    ``points`` random wall points form the SfM cloud, so MCMC starts at its cap at once.
    """
    make_scan(scan_dir, frames, images=False)
    poses = views(frames, turns=0.5)
    write_jpegs(scan_dir / "ingest" / "f01" / "frames", poses, size)
    write_sfm(scan_dir, frames)
    sparse = scan_dir / "sfm" / "colmap" / "sparse" / "0"
    width, height = size
    focal = 0.8 * width
    (sparse / "cameras.txt").write_text(
        f"1 PINHOLE {width} {height} {focal} {focal} {width / 2} {height / 2}\n"
    )
    rows = []
    for index, view in enumerate(poses, start=1):
        quat = _quat_wxyz(view.rotation)
        translation = -view.rotation @ view.centre
        values = " ".join(f"{v:.9f}" for v in (*quat, *translation))
        rows.append(f"{index} {values} 1 f01/frames/{index:06d}.jpg\n\n")
    (sparse / "images.txt").write_text("".join(rows))
    rng = np.random.default_rng(0)
    xyz = rng.random((points, 3)) * ROOM
    axis = rng.integers(0, 3, points)
    xyz[np.arange(points), axis] = rng.integers(0, 2, points) * ROOM[axis]  # onto a wall
    grey = rng.integers(30, 230, points)
    lines = (
        f"{i} {x:.4f} {y:.4f} {z:.4f} {g} {g} {g} 0.5\n"
        for i, ((x, y, z), g) in enumerate(zip(xyz, grey, strict=True), start=1)
    )
    with (sparse / "points3D.txt").open("w") as handle:
        handle.writelines(lines)


@pytest.mark.gpu
@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_profile_values_stay_within_5_5_gib_per_process(tmp_path: Path) -> None:
    """Given the low_vram_6gb profile (MCMC cap 1.5 M, 1200 px, SH degree 3) and a synthetic
    room whose SfM cloud already has 1.5 M points (the cap is reached from the first step),
    When the real stage runs 300 iterations on the GTX 1060 under DRONESCAN_VRAM_LIMIT_GB=5.0,
    Then it succeeds without OOM retry and the trainer process peak incl. CUDA context
    (nvidia-smi) stays within 5.5 GiB (Q-2, AC 1).
    """
    for image in (WORKER_IMAGE, COLMAP_IMAGE):
        if docker_image_id(image) == "missing":
            pytest.skip(f"image {image} missing: docker compose build")
    scan = tmp_path / "scan"
    write_room_scan(scan, frames=16, points=1_500_000, size=(1600, 900))

    result = recon(scan, with_splat(max_iterations=300))

    assert result.exit_code is ExitCode.OK, (result.manifest.error, result.manifest.hints)
    metrics = result.manifest.metrics
    assert metrics["oom_retry"] is False
    assert metrics["init_points_used"] == 1_500_000 and metrics["image_edge_px"] == 1200
    assert metrics["peak_vram_source"] == "process"
    assert result.manifest.peak_vram_mb is not None
    assert result.manifest.peak_vram_mb <= MAX_PROCESS_MIB
    # the trainer reports its iterations for the remaining time (KAN-93)
    assert read_progress(progress_file(scan / "recon")) == StageProgress(
        phase="train", done=300, total=300
    )
    print(f"\nprofile peak: {result.manifest.peak_vram_mb:.0f} MiB, {metrics}")


# ---------- KAN-27: quality curve for make bench ----------


def test_empty_eval_at_changes_neither_job_nor_manifest(scan: Path, docker: FakeDocker) -> None:
    """Given the profile default splat.eval_at = []
    When the stage runs
    Then the trainer gets no extra evaluations (the job equals one without eval_at), the
    cache key has no eval_at and the manifest has no curve: nothing changes without override."""
    result = recon(scan)

    [run] = docker.jobs()
    assert TrainJob.model_validate(run["job"]).eval_at == []
    assert "eval_at" not in run["job"] or run["job"]["eval_at"] == []
    assert "eval_at" not in result.manifest.params
    assert "curve" not in result.manifest.metrics


def test_eval_at_reports_the_quality_curve_without_invalidating_the_cache(
    scan: Path, docker: FakeDocker
) -> None:
    """Given a bench override splat.eval_at = [5000, 10000, 20000] (max 15 000 iterations)
    When the stage runs
    Then the trainer evaluates at 5000 and 10000 only, the curve lands in the manifest, and
    a former result without eval_at stays a cache hit (the evaluations do not change it)."""
    curve = [
        {"step": 5000, "psnr_db": 23.0, "ssim": 0.8, "gaussians": 900, "seconds": 4.0},
        {"step": 10000, "psnr_db": 25.0, "ssim": 0.86, "gaussians": 1000, "seconds": 8.0},
    ]
    docker.trainer((0, {"curve": curve}))

    result = recon(scan, with_splat(eval_at=[5000, 10000, 20000]))

    [run] = docker.jobs()
    assert TrainJob.model_validate(run["job"]).eval_at == [5000, 10000]
    assert result.manifest.metrics["curve"] == curve
    assert recon(scan).skipped


# ---------- KAN-96: phone scenes measured after training ----------


def test_eval_variants_reach_the_trainer_and_the_manifest_without_invalidating_the_cache(
    scan: Path, docker: FakeDocker
) -> None:
    """Given a bench override splat.eval_variants with two phone scenes
    When the stage runs
    Then the trainer gets both variants, their held-out values land in the manifest, and a
    former result without variants stays a cache hit (they only measure)."""
    variants = [
        SceneVariant(name="sh1", min_opacity=0.005, max_gaussians=1_500_000, sh_degree=1),
        SceneVariant(name="op0.002-sh3", min_opacity=0.002, max_gaussians=1_500_000, sh_degree=3),
    ]
    measured = [
        {"name": "sh1", "gaussians": 900, "spz_bytes": 4000, "psnr_db": 24.1, "ssim": 0.8},
        {"name": "op0.002-sh3", "gaussians": 950, "spz_bytes": 9000, "psnr_db": 24.9, "ssim": 0.82},
    ]
    docker.trainer((0, {"variants": measured}))

    result = recon(scan, with_splat(eval_variants=variants))

    [run] = docker.jobs()
    assert TrainJob.model_validate(run["job"]).eval_variants == variants
    assert "eval_variants" not in result.manifest.params
    assert result.manifest.metrics["variants"] == measured
    assert recon(scan).skipped


def test_without_eval_variants_the_manifest_has_none(scan: Path, docker: FakeDocker) -> None:
    """Given the profile default (no variants)
    When the stage runs
    Then the job has none and the manifest has no variants key."""
    result = recon(scan)

    [run] = docker.jobs()
    assert TrainJob.model_validate(run["job"]).eval_variants == []
    assert "variants" not in result.manifest.metrics


# ---------- KAN-96: the shared worker image stays compatible in both directions ----------

CONTRACT_0_1_0 = json.loads((ROOT / "tests" / "golden" / "train_contract_0.1.0.json").read_text())


def test_a_normal_job_uses_only_fields_the_shared_image_knows(
    scan: Path, docker: FakeDocker
) -> None:
    """Given the profile defaults (no eval_variants)
    When the stage writes job.json
    Then it holds only fields of the 0.1.0 contract: an image built before KAN-96
    (extra="forbid") still reads it."""
    recon(scan)

    [run] = docker.jobs()
    assert set(run["job"]) <= set(CONTRACT_0_1_0["TrainJob"])


def test_a_normal_result_uses_only_fields_the_shared_host_knows() -> None:
    """Given a trainer result without phone scenes
    When metrics.json is written
    Then it holds only fields of the 0.1.0 contract (a host on main rejected `variants: []`
    and failed two jobs with recon.prepare_failed); measured variants are written."""
    result = TrainResult(ok=True, vram_limit_gb=5.0, psnr_db=25.0)
    assert set(json.loads(result.to_json())) <= set(CONTRACT_0_1_0["TrainResult"])

    measured = result.model_copy(
        update={
            "variants": [
                VariantEvaluation(name="sh1", gaussians=1, spz_bytes=1, psnr_db=1.0, ssim=0.5)
            ]
        }
    )
    assert "variants" in json.loads(measured.to_json())
    assert "variants_error" not in json.loads(measured.to_json())
    assert TrainResult.model_validate_json(measured.to_json()) == measured


def test_a_bench_image_tag_trains_with_that_image_and_its_own_cache_key(
    scan: Path, docker: FakeDocker
) -> None:
    """Given `make bench WORKER_IMAGE=drone-scan/worker:kan96` (a branch build, KAN-96)
    When the stage runs
    Then the trainer runs in that image, and its result is no cache hit for the default image
    (whose cache key stays as before)."""
    settings = load_settings().model_copy(update={"worker_image": "drone-scan/worker:kan96"})

    result = recon(scan, settings)

    [run] = [call for call in docker.calls() if "drone-scan/worker:kan96" in call]
    assert WORKER_IMAGE not in run
    assert result.manifest.params["worker_image"] == "drone-scan/worker:kan96"
    assert result.manifest.metrics["worker_image"] == "drone-scan/worker:kan96"
    assert "worker_image" not in ReconStage().params(load_settings())
    assert not recon(scan).skipped


def test_variant_defaults_are_the_reference_sh_bits() -> None:
    """Given the SPZ encoder, the compress settings and the variant contract
    When their SH bit defaults are compared
    Then all three are the reference 5/4 bits (job.py may not import the encoder)."""
    from dronescan.export.spz import SH1_BITS, SH_REST_BITS

    variant = SceneVariant(name="sh1", min_opacity=0.005, max_gaussians=1, sh_degree=1)
    compress_cfg = load_settings().compress
    assert (variant.sh1_bits, variant.sh_rest_bits) == (SH1_BITS, SH_REST_BITS) == (5, 4)
    assert (compress_cfg.sh1_bits, compress_cfg.sh_rest_bits) == (SH1_BITS, SH_REST_BITS)
