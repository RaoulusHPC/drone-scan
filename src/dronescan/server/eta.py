# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remaining-time estimate of pipeline jobs (KAN-53, KAN-93).

Start estimate: per stage ``server.eta`` of the job's profile (`StageEta`) from what drives
its runtime: video seconds (ingest), keyframes and matched image pairs (sfm), training
iterations (recon). With several flights and sequential matching, sfm also matches pairs between
the flights (KAN-38); they count as image pairs and add their time to the phase ``match``
(`stage_model`, KAN-103). The values hold for the reference GPU (GTX 1060); ``server.eta_gpu``
scales them for other GPUs. Earlier successful runs in the workspace correct them by the median
ratio of measured to estimated runtime, but only runs with the same profile and, for GPU stages,
the same GPU.

While a stage runs, its progress file (`dronescan.common.progress`) gives the done fraction.
From ``eta_min_fraction`` on the stage's total runtime is extrapolated as elapsed time divided
by the time share of that fraction (``curve``: training slows down while the Gaussians grow),
blended with the start estimate up to ``eta_blend_until``. A stage without progress that runs
longer than estimated has an unknown remaining time (None), never a negative one.
"""

from __future__ import annotations

import bisect
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from dronescan.capture.scan import SCAN_FILE, FlightMeta, ScanError, ScanMeta, load_scan
from dronescan.common.config import ServerSettings, Settings, StageEta
from dronescan.common.progress import StageProgress
from dronescan.common.stage import MANIFEST_NAME, Manifest, load_manifest
from dronescan.sfm.merge import merge_pair_count
from dronescan.sfm.progress import MATCH

GPU_STAGES = frozenset({"sfm", "recon"})
"""Stages whose runtime depends on the GPU (``uses_gpu``); they record ``metrics.gpu``."""
INGEST = "ingest"


def flight_seconds(meta: ScanMeta, until: datetime | None = None) -> list[float]:
    """Video length per flight; ``until``: only flights added up to then."""
    flights: list[FlightMeta] = [f for f in meta.flights if until is None or f.added <= until]
    return [flight.duration_s for flight in flights]


def video_seconds(meta: ScanMeta, until: datetime | None = None) -> float:
    """Total video length of the scan; ``until``: only flights added up to then."""
    return sum(flight_seconds(meta, until))


@dataclass(frozen=True)
class Features:
    """What the runtime of a stage depends on (`StageEta`)."""

    video_s: float
    keyframes: float
    pairs: float
    iterations: float
    merge_pairs: float = 0.0  # pairs between flights (KAN-38), in addition to ``pairs``


def image_pairs(keyframes: float, settings: Settings) -> float:
    """Image pairs the sfm matcher compares: exhaustive up to the limit, else sequential."""
    if keyframes <= settings.sfm.exhaustive_max_keyframes:
        return keyframes * (keyframes - 1) / 2
    return keyframes * settings.sfm.sequential_overlap


def between_flight_pairs(keyframes: float, flights_s: Sequence[float], settings: Settings) -> float:
    """Pairs between flights sfm matches in addition (KAN-38): only with sequential matching
    and several flights. The keyframes are split by flight length (ingest records only their
    sum; it selects them at a fixed rate per second)."""
    cfg = settings.sfm
    total = sum(flights_s)
    if len(flights_s) < 2 or keyframes <= cfg.exhaustive_max_keyframes or total <= 0:
        return 0.0
    sizes = tuple(max(1, round(keyframes * seconds / total)) for seconds in flights_s)
    return float(
        merge_pair_count(sizes, cfg.merge_edge_keyframes, cfg.merge_stride, cfg.merge_max_pairs)
    )


def features(
    video_s: float,
    keyframes: float | None,
    iterations: float,
    settings: Settings,
    flights_s: Sequence[float] = (),
) -> Features:
    """Features with ``keyframes`` estimated from the video length when not known yet;
    ``flights_s``: length per flight (empty: one flight)."""
    count = keyframes if keyframes is not None else video_s * settings.ingest.keyframes_per_s
    between = between_flight_pairs(count, flights_s, settings)
    return Features(video_s, count, image_pairs(count, settings), iterations, between)


def start_value(model: StageEta, values: Features) -> float:
    """Estimated seconds on the reference GPU."""
    return (
        model.fixed_s
        + model.per_video_s * values.video_s
        + model.per_keyframe_s * values.keyframes
        + model.per_pair_s * (values.pairs + values.merge_pairs)
        + model.per_iteration_s * values.iterations
    )


def stage_model(stage: str, values: Features, settings: Settings) -> StageEta | None:
    """Start values of ``stage`` for this scan: for sfm the phase ``match`` also carries the
    pairs between flights (KAN-103), so its weight grows by their time ``E`` against the
    estimate ``T`` without them: ``(w_match * T + E) / (T + E)``, the other phases ``w * T /
    (T + E)``. Without such pairs the profile's weights (calibrated per matcher: KAN-98)."""
    model = settings.server.eta.get(stage)
    if model is None or values.merge_pairs <= 0 or MATCH not in model.phases:
        return model
    extra = model.per_pair_s * values.merge_pairs
    base = start_value(model, replace(values, merge_pairs=0.0))
    if extra <= 0 or base + extra <= 0:
        return model
    phases = {
        phase: (weight * base + (extra if phase == MATCH else 0.0)) / (base + extra)
        for phase, weight in model.phases.items()
    }
    return model.model_copy(update={"phases": phases})


def gpu_factor(table: Mapping[str, Mapping[str, float]], gpu: str | None, stage: str) -> float:
    """Factor of ``stage`` on ``gpu``; the longest model name in the GPU's name wins."""
    if gpu is None or stage not in GPU_STAGES:
        return 1.0
    matches = [model for model in table if model.lower() in gpu.lower()]
    if not matches:
        return 1.0
    return table[max(matches, key=len)].get(stage, 1.0)


def same_gpu(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.strip().lower() == b.strip().lower()


def _number(metrics: Mapping[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def ingest_keyframes(scan_dir: Path) -> float | None:
    """Keyframes of the scan's last successful ingest; None before."""
    manifest = load_manifest(scan_dir / INGEST / MANIFEST_NAME)
    if manifest is None or manifest.status != "ok":
        return None
    return _number(manifest.metrics, "keyframes")


def _run_features(scan_dir: Path, manifest: Manifest, settings: Settings) -> Features | None:
    """Features of an earlier run, as far as they were known at its start."""
    try:
        meta = load_scan(scan_dir)
    except ScanError:
        return None
    keyframes = _number(manifest.metrics, "keyframes")
    if keyframes is None and manifest.stage != INGEST:
        keyframes = ingest_keyframes(scan_dir)
    iterations = _number(manifest.metrics, "iterations") or _number(
        manifest.params, "max_iterations"
    )
    flights_s = flight_seconds(meta, until=manifest.started)
    values = features(
        sum(flights_s),
        keyframes,
        iterations if iterations is not None else settings.splat.max_iterations,
        settings,
        flights_s,
    )
    matched = _number(manifest.metrics, "merge_pairs")  # what sfm really matched (KAN-38)
    return values if matched is None else replace(values, merge_pairs=matched)


def _ratios(
    workspace: Path, stage: str, settings: Settings, model: StageEta, gpu: str | None
) -> list[float]:
    """Measured / estimated runtime of earlier ok runs with the same profile (and GPU)."""
    ratios: list[float] = []
    table = settings.server.eta_gpu
    for scan_file in workspace.glob(f"*/{SCAN_FILE}"):
        scan_dir = scan_file.parent
        manifest = load_manifest(scan_dir / stage / MANIFEST_NAME)
        if manifest is None or manifest.status != "ok" or manifest.profile != settings.profile:
            continue
        # recon manifests before KAN-93 name the GPU only as "device" (same torch name)
        run_gpu = manifest.metrics.get("gpu", manifest.metrics.get("device"))
        if stage in GPU_STAGES and not same_gpu(gpu, run_gpu if isinstance(run_gpu, str) else None):
            continue
        values = _run_features(scan_dir, manifest, settings)
        if values is None:
            continue
        predicted = start_value(model, values) * gpu_factor(table, gpu, stage)
        waited = _number(manifest.metrics, "gpu_lock_wait_s") or 0.0
        measured = (manifest.finished - manifest.started).total_seconds() - waited
        if predicted > 0 and measured > 0:
            ratios.append(measured / predicted)
    return ratios


def scan_features(workspace: Path, scan_id: str, settings: Settings) -> Features | None:
    """What drives the runtime of ``scan_id`` now; None if the scan is gone."""
    scan_dir = workspace / scan_id
    try:
        flights_s = flight_seconds(load_scan(scan_dir))
    except ScanError:  # deleted meanwhile
        return None
    keyframes = ingest_keyframes(scan_dir)
    return features(sum(flights_s), keyframes, settings.splat.max_iterations, settings, flights_s)


def estimate_stages(
    workspace: Path,
    scan_id: str,
    stages: Sequence[str],
    settings: Settings,
    gpu: str | None,
    values: Features | None = None,
) -> list[float | None]:
    """Estimated seconds per stage of ``scan_id``; None for a stage without start values.
    ``values``: the scan's `scan_features` if the caller already read them."""
    current = values if values is not None else scan_features(workspace, scan_id, settings)
    if current is None:
        return [None] * len(stages)
    estimates: list[float | None] = []
    for stage in stages:
        model = settings.server.eta.get(stage)
        if model is None:
            estimates.append(None)
            continue
        ratios = _ratios(workspace, stage, settings, model, gpu)
        factor = statistics.median(ratios) if ratios else 1.0
        scale = gpu_factor(settings.server.eta_gpu, gpu, stage)
        estimates.append(start_value(model, current) * scale * factor)
    return estimates


# --- running stage ---------------------------------------------------------------------------
def stage_fraction(model: StageEta, progress: StageProgress | None) -> float | None:
    """Done fraction of the whole stage from the progress of its current phase."""
    if progress is None or progress.phase not in model.phases:
        return None
    before = 0.0
    for phase, weight in model.phases.items():
        if phase == progress.phase:
            return min(1.0, before + weight * progress.fraction)
        before += weight
    return None  # pragma: no cover - the phase is in the mapping


def time_share(model: StageEta, fraction: float) -> float:
    """Share of the stage's runtime spent when ``fraction`` of it is done (``curve``)."""
    points = model.curve
    xs = [point[0] for point in points]
    index = min(max(bisect.bisect_right(xs, fraction), 1), len(points) - 1)
    (x0, y0), (x1, y1) = points[index - 1], points[index]
    position = min(max((fraction - x0) / (x1 - x0), 0.0), 1.0)
    return y0 + position * (y1 - y0)


def stage_remaining(
    model: StageEta,
    fraction: float | None,
    elapsed: float,
    prior: float | None,
    settings: ServerSettings,
) -> float | None:
    """Remaining seconds of a running stage; None: unknown (no progress, estimate exceeded)."""
    if fraction is None or fraction < settings.eta_min_fraction:
        if prior is None or prior <= elapsed:
            return None
        return prior - elapsed
    share = time_share(model, fraction)
    if share <= 0:
        return None if prior is None or prior <= elapsed else prior - elapsed
    measured = max(elapsed / share, elapsed)
    weight = min(1.0, fraction / settings.eta_blend_until)
    total = measured if prior is None else weight * measured + (1 - weight) * prior
    if total <= elapsed:  # the start estimate was too short: only the measurement counts
        total = measured
    return total - elapsed


@dataclass
class StageTracker:
    """Remaining time of a job while its stage ``index`` runs; decides when to send it."""

    model: StageEta | None
    prior: float | None  # start estimate of the running stage
    later: float | None  # start estimates of the following stages; None: none known
    settings: ServerSettings
    started: float  # monotonic seconds at the stage start
    _sent: tuple[float | None, float] | None = None  # last sent remaining time and when

    @classmethod
    def for_stage(
        cls,
        estimates: Sequence[float | None],
        index: int,
        model: StageEta | None,
        settings: ServerSettings,
        started: float,
    ) -> StageTracker:
        known = [e for e in estimates[index + 1 :] if e is not None]
        return cls(model, estimates[index], sum(known) if known else None, settings, started)

    def fraction(self, progress: StageProgress | None) -> float | None:
        return None if self.model is None else stage_fraction(self.model, progress)

    def remaining(self, progress: StageProgress | None, now: float) -> float | None:
        """Seconds until the job ends; None: unknown."""
        if self.model is None:  # a stage without start values does not count (KAN-53)
            return self.later
        elapsed = max(0.0, now - self.started)
        stage = stage_remaining(
            self.model, self.fraction(progress), elapsed, self.prior, self.settings
        )
        return None if stage is None else stage + (self.later or 0.0)

    def due(self, remaining: float | None, now: float) -> bool:
        """Send ``remaining``? At most every ``progress_event_s``, unless it changed by more
        than ``progress_event_change`` against the countdown of the last sent value, or turned
        unknown/known."""
        if self._sent is None:
            return True
        last, at = self._sent
        if (remaining is None) != (last is None):
            return True
        if remaining is None or last is None:
            return False
        expected = last - (now - at)
        if expected <= 0:  # the countdown ran out: the page needs a new value, but no burst
            # of events in the last minute
            return (
                remaining >= self.settings.progress_event_s
                or now - at >= self.settings.progress_event_s
            )
        change = abs(remaining - expected) / expected
        if change > self.settings.progress_event_change:
            return True
        return now - at >= self.settings.progress_event_s and abs(remaining - expected) >= 1

    def sent(self, remaining: float | None, now: float) -> None:
        self._sent = (remaining, now)

    def restart(self, now: float) -> None:
        """The stage starts computing only now (it waited for the GPU lock): count from here
        and send the next value at once."""
        self.started, self._sent = now, None

    @property
    def last_sent(self) -> tuple[float | None, float] | None:
        return self._sent


# --- accuracy (golden data, make bench) ------------------------------------------------------
REPLAY_FROM_SHARE = 0.25  # AC KAN-93: from 25 % of the job on ...
REPLAY_TOLERANCE = 0.25  # ... the shown remaining time is within ±25 % of the true one
REPLAY_FLOOR_S = 240.0  # near the end ±25 % is below the display's 1-min step: at least ±1 min


class TraceSample(BaseModel):
    """Progress file of a stage, read ``t`` seconds after the stage started."""

    model_config = ConfigDict(extra="forbid")

    t: float = Field(ge=0)
    phase: str = Field(pattern=r"^[a-z_]{1,32}$")
    done: NonNegativeInt
    total: PositiveInt


class StageTrace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: str
    seconds: float = Field(ge=0, description="Runtime without the wait for the GPU lock.")
    samples: list[TraceSample] = []


class EtaTrace(BaseModel):
    """Recorded run of a job, numbers only: golden data and ``make bench`` (KAN-93)."""

    model_config = ConfigDict(extra="forbid")

    profile: str
    gpu: str | None
    video_s: float = Field(ge=0)
    flights_s: list[float] = Field(
        default=[], description="Video seconds per flight (KAN-103); empty: one flight."
    )
    keyframes: int | None = Field(default=None, description="After ingest; None: unknown.")
    iterations: PositiveInt
    overrides: dict[str, dict[str, int | float | str]] = Field(
        default={},
        description="Profile values the run changed, per section (e.g. sfm), so that the replay "
        "estimates the same matcher (KAN-103).",
    )
    stages: list[StageTrace]


@dataclass(frozen=True)
class ReplayPoint:
    share: float  # elapsed share of the job
    actual_s: float  # true remaining seconds
    shown_s: float | None  # what the page shows (countdown of the last sent value); None: unknown

    @property
    def deviation(self) -> float:
        """|shown - actual| relative to the actual value (at least REPLAY_FLOOR_S); unknown: inf."""
        if self.shown_s is None:
            return float("inf")
        return abs(self.shown_s - self.actual_s) / max(self.actual_s, REPLAY_FLOOR_S)


def trace_estimates(
    trace: EtaTrace, values: Features, stages: Sequence[str], settings: Settings
) -> list[float | None]:
    """Start estimates of ``stages`` for the recorded run, without history (factor 1)."""
    estimates: list[float | None] = []
    for name in stages:
        model = settings.server.eta.get(name)
        scale = gpu_factor(settings.server.eta_gpu, trace.gpu, name)
        estimates.append(None if model is None else start_value(model, values) * scale)
    return estimates


def start_estimate(trace: EtaTrace, stage: str, settings: Settings) -> float | None:
    """Start estimate of ``stage`` once ingest has run (keyframes known): ``make bench`` compares
    it with the measured runtime (KAN-103)."""
    values = features(trace.video_s, trace.keyframes, trace.iterations, settings, trace.flights_s)
    return trace_estimates(trace, values, [stage], settings)[0]


def with_overrides(settings: Settings, overrides: Mapping[str, Mapping[str, Any]]) -> Settings:
    """``settings`` with the profile values a recorded run changed (`EtaTrace.overrides`),
    validated like the environment variables the stages read; ValueError for an unknown
    section or an invalid value."""
    if not overrides:
        return settings
    data = settings.model_dump()
    for section, values in overrides.items():
        if not isinstance(data.get(section), dict):
            raise ValueError(f"unknown settings section: {section}")
        data[section] = {**data[section], **values}
    return Settings.model_validate(data)


def _progress_at(stage: StageTrace, t: float) -> StageProgress | None:
    times = [sample.t for sample in stage.samples]
    index = bisect.bisect_right(times, t) - 1
    if index < 0:
        return None
    sample = stage.samples[index]
    return StageProgress(phase=sample.phase, done=sample.done, total=sample.total)


def replay(trace: EtaTrace, settings: Settings) -> list[ReplayPoint]:
    """Replay ``trace`` through the queue's estimate, polled every ``progress_poll_s``.

    Without history (factor 1): the accuracy of the start values plus the extrapolation.
    """
    server = settings.server
    names = [stage.stage for stage in trace.stages]
    total = sum(stage.seconds for stage in trace.stages)
    points: list[ReplayPoint] = []
    offset = 0.0
    for index, stage in enumerate(trace.stages):
        keyframes = trace.keyframes if index > 0 else None  # known once ingest has run
        values = features(trace.video_s, keyframes, trace.iterations, settings, trace.flights_s)
        estimates = trace_estimates(trace, values, names, settings)
        tracker = StageTracker.for_stage(
            estimates, index, stage_model(stage.stage, values, settings), server, offset
        )
        tracker.sent(tracker.remaining(None, offset), offset)
        t = 0.0
        while t < stage.seconds:
            now = offset + t
            remaining = tracker.remaining(_progress_at(stage, t), now)
            if tracker.due(remaining, now):
                tracker.sent(remaining, now)
            last = tracker.last_sent
            shown = None if last is None or last[0] is None else last[0] - (now - last[1])
            points.append(
                ReplayPoint(now / total, total - now, shown if shown and shown > 0 else None)
            )
            t += server.progress_poll_s
        offset += stage.seconds
    return points


def max_deviation(points: Sequence[ReplayPoint], from_share: float = REPLAY_FROM_SHARE) -> float:
    """Largest deviation from ``from_share`` of the job on (0 without such points)."""
    return max((p.deviation for p in points if p.share >= from_share), default=0.0)
