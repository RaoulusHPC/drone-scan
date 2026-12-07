# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remaining-time estimate of pipeline jobs (KAN-53, US-038; KAN-93).

AC KAN-53: "Fortschritt mit geschätzter Restzeit". AC KAN-93: the estimate uses what drives the
runtime (keyframes, iterations, GPU, profile), history only from runs with the same profile and
GPU, and long stages extrapolate from their progress; an overrun without progress is "unknown",
never "gleich fertig". Accuracy: replayed traces stay within ±25 % from 25 % of the job on.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dronescan.capture.scan import SCAN_FILE, FlightMeta, ScanMeta
from dronescan.common.config import Settings, StageEta, available_profiles, load_settings
from dronescan.common.progress import StageProgress
from dronescan.server.eta import (
    EtaTrace,
    StageTrace,
    StageTracker,
    TraceSample,
    estimate_stages,
    gpu_factor,
    image_pairs,
    max_deviation,
    replay,
    stage_fraction,
    stage_remaining,
    time_share,
    video_seconds,
)
from dronescan.server.queue import PIPELINE

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GTX_1060 = "NVIDIA GeForce GTX 1060 6GB"
RTX_2070S = "NVIDIA GeForce RTX 2070 SUPER"
MODEL = {
    "ingest": StageEta(fixed_s=10, per_video_s=1),
    "sfm": StageEta(fixed_s=0, per_keyframe_s=2),
    "recon": StageEta(fixed_s=100, per_iteration_s=0.1),
}
ITERATIONS = 1000


def flight(index: int, duration_s: float, added: datetime = T0) -> FlightMeta:
    return FlightMeta(
        id=f"f{index:02d}",
        source_name=f"flug{index}.mp4",
        sha256="0" * 64,
        added=added,
        width=1920,
        height=1080,
        display_width=1920,
        display_height=1080,
        rotation=0,
        fps=30.0,
        duration_s=duration_s,
        codec="h264",
    )


def write_scan(workspace: Path, scan_id: str, *flights: FlightMeta) -> Path:
    path = workspace / scan_id
    path.mkdir(parents=True)
    meta = ScanMeta(id=scan_id, name=scan_id, created=T0, flights=list(flights))
    (path / SCAN_FILE).write_text(meta.model_dump_json())
    return path


def write_manifest(
    scan: Path,
    stage: str,
    seconds: float,
    profile: str = "low_vram_6gb",
    status: str = "ok",
    started: datetime = T0 + timedelta(hours=1),
    metrics: dict[str, object] | None = None,
) -> None:
    (scan / stage).mkdir(exist_ok=True)
    manifest: dict[str, object] = {
        "stage": stage,
        "version": "1",
        "profile": profile,
        "inputs": {},
        "params": {},
        "tools": {},
        "started": started.isoformat(),
        "finished": (started + timedelta(seconds=seconds)).isoformat(),
        "peak_vram_mb": None,
        "status": status,
        "exit_code": 0 if status == "ok" else 20,
        "metrics": metrics or {},
    }
    (scan / stage / "manifest.json").write_text(json.dumps(manifest))


def settings(profile: str = "low_vram_6gb", **server: object) -> Settings:
    """``profile`` with the test start values (MODEL) and ITERATIONS training iterations."""
    base = load_settings(profile)
    update = {"eta": MODEL, **server}
    return base.model_copy(
        update={
            "server": base.server.model_copy(update=update),
            "splat": base.splat.model_copy(update={"max_iterations": ITERATIONS}),
        }
    )


def estimate(
    workspace: Path, scan_id: str, stages: list[str], gpu: str | None = GTX_1060, **kw: Any
) -> list[float | None]:
    return estimate_stages(workspace, scan_id, stages, settings(**kw), gpu)


def test_video_seconds_sums_flights() -> None:
    """Given a scan with two flights, the estimate is based on their total length."""
    meta = ScanMeta(id="s", name="s", created=T0, flights=[flight(1, 20), flight(2, 10.5)])
    assert video_seconds(meta) == pytest.approx(30.5)


def test_start_values_without_history(tmp_path: Path) -> None:
    """Given no earlier run and no ingest yet, When estimating,
    Then ingest uses the video length, sfm the keyframes expected from it (video seconds x
    ingest.keyframes_per_s) and recon the iterations of the profile."""
    write_scan(tmp_path, "neu", flight(1, 30))
    keyframes = 30 * load_settings("low_vram_6gb").ingest.keyframes_per_s
    assert estimate(tmp_path, "neu", ["ingest", "sfm", "recon"]) == [
        pytest.approx(40.0),
        pytest.approx(2 * keyframes),
        pytest.approx(100 + 0.1 * ITERATIONS),
    ]


def test_keyframes_of_the_ingest_replace_the_guess(tmp_path: Path) -> None:
    """Given an ingest that selected 7 keyframes (AC: keyframes instead of video seconds),
    Then sfm is estimated from 7 keyframes, whatever the video length."""
    scan = write_scan(tmp_path, "neu", flight(1, 300))
    write_manifest(scan, "ingest", 10, metrics={"keyframes": 7})
    assert estimate(tmp_path, "neu", ["sfm"]) == [pytest.approx(14.0)]


def test_image_pairs_follow_the_matcher() -> None:
    """Exhaustive matching grows quadratically, sequential linearly with the overlap."""
    cfg = load_settings("low_vram_6gb")
    assert image_pairs(10, cfg) == 45
    big = cfg.sfm.exhaustive_max_keyframes + 1
    assert image_pairs(big, cfg) == big * cfg.sfm.sequential_overlap


def test_unknown_stage_has_no_estimate(tmp_path: Path) -> None:
    """Given a stage without start values (e.g. a later search index), it is None."""
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest", "search"]) == [40.0, None]


def test_gpu_factor_scales_gpu_stages_only(tmp_path: Path) -> None:
    """Given a faster GPU in server.eta_gpu (AC: GPU 1060 vs. 2070),
    Then recon and sfm are scaled, the CPU stage ingest is not; the longest name wins."""
    table = {"RTX 2070": {"recon": 0.5}, "RTX 2070 SUPER": {"recon": 0.25, "sfm": 0.8}}
    assert gpu_factor(table, RTX_2070S, "recon") == 0.25
    assert gpu_factor(table, RTX_2070S, "ingest") == 1.0
    assert gpu_factor(table, GTX_1060, "recon") == 1.0
    assert gpu_factor(table, None, "recon") == 1.0
    write_scan(tmp_path, "neu", flight(1, 30))
    fast = estimate(tmp_path, "neu", ["ingest", "recon"], RTX_2070S, eta_gpu=table)
    assert fast == [pytest.approx(40.0), pytest.approx(0.25 * (100 + 0.1 * ITERATIONS))]


def test_shipped_profiles_scale_the_rtx_2070_super_from_the_bench() -> None:
    """PM decision: recon on the RTX 2070 SUPER from make bench (721 s vs. ~2700 s)."""
    table = load_settings("low_vram_6gb").server.eta_gpu
    assert gpu_factor(table, RTX_2070S, "recon") == pytest.approx(0.27)
    assert 0 < gpu_factor(table, "NVIDIA GeForce RTX 2060", "recon") < 1


def test_history_corrects_by_median_ratio(tmp_path: Path) -> None:
    """Given earlier runs that took 2x, 3x and 10x the start value, Then the median (3x) is used."""
    for name, factor in (("a", 2), ("b", 3), ("c", 10)):
        scan = write_scan(tmp_path, name, flight(1, 10))  # start value ingest: 20 s
        write_manifest(scan, "ingest", 20 * factor)
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [pytest.approx(120.0)]


def test_history_ignores_other_profiles_and_failed_runs(tmp_path: Path) -> None:
    """Given runs of another profile or not ok, Then they do not change the estimate."""
    other = write_scan(tmp_path, "a", flight(1, 10))
    write_manifest(other, "ingest", 999, profile="default_8gb")
    failed = write_scan(tmp_path, "b", flight(1, 10))
    write_manifest(failed, "ingest", 999, status="quality_insufficient")
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [40.0]


def test_preview_profile_estimates_recon_with_its_iterations(tmp_path: Path) -> None:
    """Given the shipped preview and full profiles (KAN-100) and a full run in the history,
    When a job's stages are estimated with each profile,
    Then recon of the preview counts its own (fewer) iterations, the earlier full run does
    not correct it, and the stages before recon are estimated alike.
    """
    full_cfg, preview_cfg = load_settings("low_vram_6gb"), load_settings("preview_6gb")
    model = preview_cfg.server.eta["recon"]
    earlier = write_scan(tmp_path, "alt", flight(1, 30))
    write_manifest(earlier, "recon", 99999, metrics={"gpu": GTX_1060})  # low_vram_6gb, slow
    write_scan(tmp_path, "neu", flight(1, 30))
    stages = ["ingest", "sfm", "recon"]

    full = estimate_stages(tmp_path, "neu", stages, full_cfg, GTX_1060)
    preview = estimate_stages(tmp_path, "neu", stages, preview_cfg, GTX_1060)

    assert preview[:2] == full[:2]
    iterations = preview_cfg.splat.max_iterations
    assert preview[2] == pytest.approx(model.fixed_s + model.per_iteration_s * iterations)
    full_model = full_cfg.server.eta["recon"]
    assert full[2] is not None
    assert full[2] > 10 * (full_model.fixed_s + full_model.per_iteration_s * 15000)


def test_history_of_gpu_stages_only_from_the_same_gpu(tmp_path: Path) -> None:
    """Given recon runs on another GPU or without a recorded GPU (AC: factor only from runs
    with the same profile and GPU), Then only the run on the same GPU corrects the estimate."""
    start = 100 + 0.1 * ITERATIONS
    for name, gpu, factor in (("a", RTX_2070S, 0.1), ("b", None, 9.0), ("c", GTX_1060, 2.0)):
        scan = write_scan(tmp_path, name, flight(1, 10))
        metrics: dict[str, object] = {"iterations": ITERATIONS}
        if gpu is not None:
            metrics["gpu"] = gpu
        write_manifest(scan, "recon", start * factor, metrics=metrics)
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["recon"]) == [pytest.approx(2 * start)]
    assert estimate(tmp_path, "neu", ["recon"], gpu=None) == [pytest.approx(start)]


def test_history_uses_the_features_of_the_earlier_run(tmp_path: Path) -> None:
    """Given an earlier recon with 2000 iterations that took exactly its start value,
    Then the factor is 1 (its own iterations count, not the current profile's)."""
    scan = write_scan(tmp_path, "a", flight(1, 10))
    write_manifest(scan, "recon", 100 + 0.1 * 2000, metrics={"iterations": 2000, "gpu": GTX_1060})
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["recon"]) == [pytest.approx(100 + 0.1 * ITERATIONS)]


def test_history_subtracts_the_wait_for_the_gpu_lock(tmp_path: Path) -> None:
    """Given a run that waited 50 s for the GPU lock, Then that wait is not runtime."""
    scan = write_scan(tmp_path, "a", flight(1, 10))
    write_manifest(scan, "ingest", 20 + 50, metrics={"gpu_lock_wait_s": 50})
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [pytest.approx(40.0)]


def test_history_ignores_broken_files(tmp_path: Path) -> None:
    """Given an unreadable manifest or scan file, Then it is skipped, not fatal."""
    scan = write_scan(tmp_path, "a", flight(1, 10))
    (scan / "ingest").mkdir()
    (scan / "ingest" / "manifest.json").write_text("{kaputt")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / SCAN_FILE).write_text("{kaputt")
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [40.0]


def test_history_counts_only_flights_present_at_the_run(tmp_path: Path) -> None:
    """Given a flight added after the run, Then the run's video length excludes it."""
    scan = write_scan(tmp_path, "a", flight(1, 10), flight(2, 50, added=T0 + timedelta(days=1)))
    write_manifest(scan, "ingest", 40)  # 2x the start value for 10 s of video
    write_scan(tmp_path, "neu", flight(1, 30))
    assert estimate(tmp_path, "neu", ["ingest"]) == [pytest.approx(80.0)]


def test_missing_scan_gives_no_estimate(tmp_path: Path) -> None:
    """Given a scan deleted meanwhile, Then no estimate instead of an error."""
    assert estimate(tmp_path, "weg", ["ingest"]) == [None]


@pytest.mark.parametrize("profile", available_profiles())
def test_every_profile_has_start_values_for_exactly_the_pipeline(profile: str) -> None:
    """Given a shipped profile, Then server.eta names every pipeline stage and nothing else
    (a typo such as ``recn`` would silently drop the stage from the remaining time)."""
    assert set(load_settings(profile).server.eta) == set(PIPELINE)


@pytest.mark.parametrize("profile", available_profiles())
def test_progress_phases_match_what_the_stages_write(profile: str) -> None:
    """The phase names in server.eta are the ones the trainer and sfm write (else no
    extrapolation)."""
    eta = load_settings(profile).server.eta
    assert list(eta["recon"].phases) == ["train"]
    assert list(eta["sfm"].phases) == ["extract", "match", "map"]


# --- running stage ---------------------------------------------------------------------------
SERVER = load_settings("low_vram_6gb").server  # eta_min_fraction 0.03, eta_blend_until 0.25
LINEAR = StageEta(fixed_s=0, phases={"train": 1.0})


def progress(done: int, total: int = 100, phase: str = "train") -> StageProgress:
    return StageProgress(phase=phase, done=done, total=total)


def test_stage_fraction_weights_the_phases() -> None:
    """Given sfm phases extract 0.2 / match 0.3 / map 0.5, When half of match is done,
    Then the stage is 0.2 + 0.15 = 35 % done; an unknown phase gives no fraction."""
    model = StageEta(fixed_s=0, phases={"extract": 0.2, "match": 0.3, "map": 0.5})
    assert stage_fraction(model, progress(50, phase="match")) == pytest.approx(0.35)
    assert stage_fraction(model, progress(1, phase="other")) is None
    assert stage_fraction(model, None) is None


def test_time_share_follows_the_curve() -> None:
    model = StageEta(fixed_s=0, curve=[(0, 0), (0.5, 0.25), (1, 1)])
    assert time_share(model, 0.25) == pytest.approx(0.125)
    assert time_share(model, 0.75) == pytest.approx(0.625)
    assert time_share(model, 1.0) == pytest.approx(1.0)


def test_extrapolation_from_progress_replaces_a_wrong_start_estimate() -> None:
    """Given a start estimate of 600 s for a stage that is 50 % done after 600 s
    (AC: real progress, extrapolated), Then about 600 s remain, not 0."""
    remaining = stage_remaining(LINEAR, 0.5, 600, 600, SERVER)
    assert remaining == pytest.approx(600)


def test_extrapolation_is_blended_early_on() -> None:
    """Given 10 % progress after 100 s and a start estimate of 2000 s, Then the remaining time
    lies between pure extrapolation (900 s) and the start estimate (1900 s)."""
    remaining = stage_remaining(LINEAR, 0.1, 100, 2000, SERVER)
    assert remaining is not None and 900 < remaining < 1900


def test_overrun_without_progress_is_unknown_not_gleich_fertig() -> None:
    """Given a stage without progress that runs longer than its estimate (AC 3),
    Then the remaining time is unknown (None), never 0 or negative."""
    assert stage_remaining(LINEAR, None, 700, 600, SERVER) is None
    assert stage_remaining(LINEAR, None, 100, 600, SERVER) == pytest.approx(500)


def test_tracker_adds_the_later_stages_and_skips_stages_without_model() -> None:
    """The job's remaining time is the running stage plus the start values of the later ones."""
    tracker = StageTracker.for_stage([10.0, 100.0, None, 5.0], 1, LINEAR, SERVER, 0.0)
    assert tracker.remaining(None, 40.0) == pytest.approx(60 + 5)
    without = StageTracker.for_stage([10.0, None, 5.0], 1, None, SERVER, 0.0)
    assert without.remaining(None, 40.0) == pytest.approx(5)
    assert StageTracker.for_stage([None, None], 0, None, SERVER, 0.0).remaining(None, 1) is None


def test_tracker_sends_at_most_every_60_s_unless_it_changed_by_10_percent() -> None:
    """[PM] condition 3: one progress event at most every 60 s or on > 10 % change."""
    tracker = StageTracker.for_stage([1000.0], 0, LINEAR, SERVER, 0.0)
    tracker.sent(1000.0, 0.0)
    assert not tracker.due(995.0, 5.0)  # follows the countdown: nothing new
    assert not tracker.due(1050.0, 5.0)  # +5.5 %, within 60 s
    assert tracker.due(1200.0, 5.0)  # +20 %: at once
    assert tracker.due(1000.0, 61.0)  # 61 s later and 61 s off the countdown
    assert tracker.due(None, 10.0)  # turned unknown
    tracker.sent(None, 10.0)
    assert not tracker.due(None, 200.0)  # stays unknown: nothing to send


# --- accuracy ---------------------------------------------------------------------------------
def linear_trace(train_seconds: float, prior_scale: float = 1.0) -> EtaTrace:
    """A job whose recon progresses evenly over ``train_seconds``."""
    samples = [
        TraceSample(t=train_seconds * i / 100, phase="train", done=i * 10, total=1000)
        for i in range(1, 101)
    ]
    return EtaTrace(
        profile="low_vram_6gb",
        gpu=GTX_1060,
        video_s=30,
        keyframes=60,
        iterations=1000,
        stages=[
            StageTrace(stage="ingest", seconds=40),
            StageTrace(stage="recon", seconds=train_seconds, samples=samples),
        ],
    )


def replay_settings() -> Settings:
    linear = StageEta(fixed_s=0, per_iteration_s=1.0, phases={"train": 1.0})
    return settings(eta={"ingest": MODEL["ingest"], "recon": linear})


def test_replay_of_a_run_as_estimated_is_exact() -> None:
    """Given a recorded run that matches the start values, Then the replay shows the true
    remaining time from 25 % on."""
    points = replay(linear_trace(1000), replay_settings())
    assert points and max_deviation(points) < 0.05  # sampling: progress every 10 s, poll 5 s


def test_replay_corrects_a_start_estimate_that_is_twice_too_short() -> None:
    """Given a recon that takes twice its start value, Then the extrapolation from the progress
    brings the shown remaining time within ±25 % from 25 % of the job on."""
    points = replay(linear_trace(2000), replay_settings())
    assert max_deviation(points) <= 0.25
    early = [p for p in points if p.share < 0.1 and p.shown_s is not None]
    assert any(p.deviation > 0.25 for p in early)  # the start value alone is far off


GOLDEN = Path(__file__).parent / "golden" / "eta_trace_1060.json"


def test_golden_trace_kurz_mp4_on_the_gtx_1060_within_25_percent() -> None:
    """Given the recorded run of kurz.mp4 on the GTX 1060 with low_vram_6gb (numbers only,
    from make bench), When it is replayed through the shipped profile,
    Then the shown remaining time is within ±25 % of the true one from 25 % progress on (AC 4),
    but at least ±1 min: the page shows whole minutes (PO/PM decision, KAN-93).
    Source: ``jq '.rooms[] | select(.id == "kurz") | .eta_trace' bench.json`` of that run.
    """
    trace = EtaTrace.model_validate_json(GOLDEN.read_text(encoding="utf-8"))
    assert trace.profile == "low_vram_6gb" and trace.gpu and "1060" in trace.gpu
    assert [s.stage for s in trace.stages] == list(PIPELINE)
    assert max_deviation(replay(trace, load_settings("low_vram_6gb"))) <= 0.25


GOLDEN_PREVIEW = Path(__file__).parent / "golden" / "eta_trace_2070_preview.json"


def test_golden_trace_kurz_mp4_preview_on_the_rtx_2070_super_within_25_percent() -> None:
    """Given the recorded quick preview of kurz.mp4 on the RTX 2070 SUPER with preview_6gb
    (KAN-100, numbers only, from make bench PROFILE=preview_6gb), When it is replayed through
    the shipped profile, Then the shown remaining time is within ±25 % (at least ±1 min) from
    25 % progress on, as for the full profile (KAN-93).
    """
    trace = EtaTrace.model_validate_json(GOLDEN_PREVIEW.read_text(encoding="utf-8"))
    assert trace.profile == "preview_6gb" and trace.gpu and "2070 SUPER" in trace.gpu
    assert trace.iterations == load_settings("preview_6gb").splat.max_iterations
    assert [s.stage for s in trace.stages] == list(PIPELINE)
    assert max_deviation(replay(trace, load_settings("preview_6gb"))) <= 0.25


def test_preview_profiles_have_their_own_training_model() -> None:
    """A preview stops growing Gaussians earlier (MCMC refines until 80 % of its iterations):
    its iterations are cheaper on average and its time curve is flatter than the one of the
    full run, so each preview profile overrides recon's per_iteration_s and curve."""
    for full_name in ("low_vram_6gb", "default_8gb"):
        full = load_settings(full_name)
        preview = load_settings(full.server.preview_profile or "")
        full_recon, preview_recon = full.server.eta["recon"], preview.server.eta["recon"]
        assert preview_recon.per_iteration_s < full_recon.per_iteration_s
        assert preview_recon.curve != full_recon.curve
        assert preview_recon.fixed_s == full_recon.fixed_s
        assert preview_recon.phases == full_recon.phases


def test_tracker_does_not_burst_after_the_countdown_ran_out() -> None:
    """Given the last sent value has been counted down to 0 (review KAN-93), Then a new value
    under a minute is not sent every poll, but a longer one or after 60 s is."""
    tracker = StageTracker.for_stage([100.0], 0, LINEAR, SERVER, 0.0)
    tracker.sent(10.0, 0.0)
    assert not tracker.due(5.0, 20.0)
    assert tracker.due(300.0, 20.0)
    assert tracker.due(5.0, 61.0)


def test_restart_counts_the_stage_from_its_real_start() -> None:
    """Given a stage that waited 600 s for the GPU lock (review KAN-93), When it restarts,
    Then the elapsed time and the next event count from the real start."""
    tracker = StageTracker.for_stage([1000.0], 0, LINEAR, SERVER, 0.0)
    tracker.sent(1000.0, 0.0)
    tracker.restart(600.0)
    assert tracker.remaining(progress(50), 1100.0) == pytest.approx(500, rel=0.01)
    assert tracker.due(500.0, 600.5)
