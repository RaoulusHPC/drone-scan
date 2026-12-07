# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-flight and per-scan quality assessment (KAN-34, KAN-99).

Criteria: sharpness, exposure, motion, coverage (KAN-34) and texture, turning (KAN-99).

Three of the four dimensions are a share of the keyframe windows already decided by
`select_keyframes` (KAN-33, ``Reason``): how many were lost to blur (sharpness), how many
were duplicates of the last keyframe (motion: the camera stood still) and how many produced
a new keyframe at all (coverage, (grob) per US-019). Ratios are self-calibrating per video
(the underlying ``Reason`` already compares each frame against that video's own median), so
the profile's thresholds stay meaningful across very different cameras and lighting; only
exposure needs the raw brightness, measured during decoding. Texture and turning are the
share of the video with too little structure for features, or turned too fast for
consecutive views to overlap (`FlightMeasures`); both also name the passages (video time).
``Criterion`` carries the German hints that become either a warning (yellow) or, if the
whole scan is red, exit 20 (Q-9) unless the user accepts it (``--accept-quality``).

``FlightQuality`` is the content of ``ingest/<flight_id>/quality.json``; ``ScanQuality`` is
the per-scan summary stored under ``metrics.quality`` in ``ingest/manifest.json`` (viewer
ampel, KAN-43).
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel

from dronescan.common.config import IngestSettings
from dronescan.ingest.hints import (
    HINT_AVOID_BACKLIGHT,
    HINT_DAYLIGHT,
    HINT_DOORWAYS_TWICE,
    HINT_KEEP_MOVING,
    HINT_LIGHTS_ON,
    HINT_LOW_TEXTURE,
    HINT_MOVE_SLOWLY,
    HINT_RECORD_LONGER,
    turn_hint,
)

if TYPE_CHECKING:
    # `selection` and `motion` import numpy at module level; keep the CLI's fast start
    # (`drone-scan --help`, CLAUDE.md) by only importing them for real inside `assess_flight`.
    from dronescan.ingest.motion import Shift
    from dronescan.ingest.selection import Selection

QUALITY_FILE = "quality.json"
_NEUTRAL_BRIGHTNESS = 128.0  # assumed when nothing could be measured (no decoded frames)


class TrafficLight(StrEnum):
    """Overall assessment of one criterion, a flight or a scan (viewer ampel, KAN-43)."""

    GREEN = "grün"
    YELLOW = "gelb"
    RED = "rot"


_ORDER = {TrafficLight.GREEN: 0, TrafficLight.YELLOW: 1, TrafficLight.RED: 2}


def worst(lights: Sequence[TrafficLight]) -> TrafficLight:
    """The least favourable light; green for an empty sequence (nothing to report)."""
    return max(lights, key=_ORDER.__getitem__, default=TrafficLight.GREEN)


class Criterion(BaseModel):
    """One assessed dimension; ``hints`` is empty exactly when ``light`` is green."""

    light: TrafficLight
    value: float
    hints: list[str] = []


Passage = tuple[float, float]  # video time in seconds: start, end


class FlightQuality(BaseModel):
    """Content of ``ingest/<flight_id>/quality.json`` (US-019 AC1, KAN-99)."""

    flight_id: str
    overall: TrafficLight
    sharpness: Criterion
    exposure: Criterion
    motion: Criterion
    coverage: Criterion
    # KAN-99; None in results written before (published models keep their quality.json)
    texture: Criterion | None = None
    turning: Criterion | None = None
    texture_passages: list[Passage] = []  # weak texture
    turn_passages: list[Passage] = []  # turned too fast or no common view
    fov_deg: float | None = None  # along the long image edge, from the camera or the profile
    turn_p90_deg_s: float | None = None

    @property
    def criteria(self) -> list[Criterion]:
        optional = (self.texture, self.turning)
        return [
            self.sharpness,
            self.exposure,
            self.motion,
            self.coverage,
            *(c for c in optional if c is not None),
        ]

    @property
    def hints(self) -> list[str]:
        """All hints of the non-green criteria, deduplicated, in a stable order."""
        seen: dict[str, None] = {}
        for criterion in self.criteria:
            for hint in criterion.hints:
                seen.setdefault(hint, None)
        return list(seen)


class ScanQuality(BaseModel):
    """Per-scan summary: overall ampel, each flight's ampel, deduplicated hints."""

    overall: TrafficLight
    flights: dict[str, TrafficLight]
    hints: list[str]
    # Red, but processed anyway on request (`ingest --accept-quality`, KAN-99).
    accepted: bool = False


@dataclass(frozen=True)
class FlightMeasures:
    """Per analysed frame (same order as the selection): what texture and turning need."""

    times: Sequence[float]
    texture: Sequence[float]  # share of textured cells per frame
    shifts: Sequence[Shift | None]  # to the previous frame; None: first or not measurable
    fov_deg: float


def _ratio_light(value: float, warn: float, bad: float) -> TrafficLight:
    """A loss ratio (share of windows lost to some problem): higher is worse."""
    if value >= bad:
        return TrafficLight.RED
    if value >= warn:
        return TrafficLight.YELLOW
    return TrafficLight.GREEN


def _coverage_light(value: float, min_ratio: float, target_ratio: float) -> TrafficLight:
    """A usable-share ratio: lower is worse."""
    if value < min_ratio:
        return TrafficLight.RED
    if value < target_ratio:
        return TrafficLight.YELLOW
    return TrafficLight.GREEN


def _exposure_light(value: float, cfg: IngestSettings) -> TrafficLight:
    if value < cfg.exposure_dark_bad or value > cfg.exposure_bright_bad:
        return TrafficLight.RED
    if value < cfg.exposure_dark_warn or value > cfg.exposure_bright_warn:
        return TrafficLight.YELLOW
    return TrafficLight.GREEN


def assess_flight(
    flight_id: str,
    selection: Selection,
    brightness: Sequence[float],
    cfg: IngestSettings,
    measures: FlightMeasures | None = None,
) -> FlightQuality:
    """Assess one flight from its keyframe `Selection` (KAN-33) and measured brightness;
    texture and turning only with ``measures`` (KAN-99)."""
    from dronescan.ingest.selection import Reason  # see the TYPE_CHECKING import above

    windows = len({frame.window for frame in selection.frames})
    counts = {reason: sum(1 for f in selection.frames if f.reason is reason) for reason in Reason}

    blurry_ratio = counts[Reason.BLURRY] / windows if windows else 0.0
    sharpness_light = _ratio_light(blurry_ratio, cfg.blurry_warn_ratio, cfg.blurry_bad_ratio)
    sharpness = Criterion(
        light=sharpness_light,
        value=blurry_ratio,
        hints=[] if sharpness_light is TrafficLight.GREEN else [HINT_MOVE_SLOWLY, HINT_LIGHTS_ON],
    )

    exposure_value = statistics.median(brightness) if brightness else _NEUTRAL_BRIGHTNESS
    exposure_light = _exposure_light(exposure_value, cfg)
    exposure_hint = (
        HINT_DAYLIGHT if exposure_value < cfg.exposure_dark_warn else HINT_AVOID_BACKLIGHT
    )
    exposure = Criterion(
        light=exposure_light,
        value=exposure_value,
        hints=[] if exposure_light is TrafficLight.GREEN else [exposure_hint],
    )

    duplicate_ratio = counts[Reason.DUPLICATE] / windows if windows else 0.0
    motion_light = _ratio_light(duplicate_ratio, cfg.duplicate_warn_ratio, cfg.duplicate_bad_ratio)
    motion = Criterion(
        light=motion_light,
        value=duplicate_ratio,
        hints=[] if motion_light is TrafficLight.GREEN else [HINT_KEEP_MOVING],
    )

    coverage_value = len(selection.keyframes) / windows if windows else 0.0
    coverage_light = _coverage_light(
        coverage_value, cfg.min_coverage_ratio, cfg.target_coverage_ratio
    )
    coverage = Criterion(
        light=coverage_light,
        value=coverage_value,
        hints=[] if coverage_light is TrafficLight.GREEN else [HINT_RECORD_LONGER],
    )

    quality = FlightQuality(
        flight_id=flight_id,
        overall=TrafficLight.GREEN,
        sharpness=sharpness,
        exposure=exposure,
        motion=motion,
        coverage=coverage,
    )
    if measures is not None:
        quality = _assess_texture_and_turning(quality, measures, cfg)
    return quality.model_copy(update={"overall": worst([c.light for c in quality.criteria])})


def _assess_texture_and_turning(
    quality: FlightQuality, measures: FlightMeasures, cfg: IngestSettings
) -> FlightQuality:
    from dronescan.ingest.motion import assess_turns, merge_passages

    frame_s = 1 / cfg.analysis_fps
    weak = [t < cfg.texture_min_ratio for t in measures.texture]
    weak_ratio = sum(weak) / len(weak) if weak else 0.0
    texture_light = _ratio_light(weak_ratio, cfg.texture_warn_ratio, cfg.texture_bad_ratio)
    texture_passages = merge_passages(
        [(t, t + frame_s) for t, w in zip(measures.times, weak, strict=True) if w],
        cfg.passage_merge_gap_s,
    )
    # A turn cannot be measured on a structureless view: that is the texture criterion's job.
    shifts = [
        shift if index > 0 and not weak[index] and not weak[index - 1] else None
        for index, shift in enumerate(measures.shifts)
    ]
    turns = assess_turns(
        measures.times,
        shifts,
        fov_deg=measures.fov_deg,
        max_deg_s=cfg.max_turn_deg_s,
        min_peak=cfg.min_overlap_peak,
        merge_gap_s=cfg.passage_merge_gap_s,
    )
    fast_ratio = turns.fast / turns.measured if turns.measured else 0.0
    turn_light = _ratio_light(fast_ratio, cfg.fast_turn_warn_ratio, cfg.fast_turn_bad_ratio)
    green = TrafficLight.GREEN
    return quality.model_copy(
        update={
            "texture": Criterion(
                light=texture_light,
                value=weak_ratio,
                hints=[] if texture_light is green else [HINT_LOW_TEXTURE, HINT_LIGHTS_ON],
            ),
            "turning": Criterion(
                light=turn_light,
                value=fast_ratio,
                hints=[] if turn_light is green else [turn_hint(cfg.max_turn_deg_s)],
            ),
            "texture_passages": texture_passages,
            "turn_passages": turns.ranges,
            "fov_deg": round(measures.fov_deg, 1),
            "turn_p90_deg_s": None if turns.p90_deg_s is None else round(turns.p90_deg_s, 1),
        }
    )


def aggregate_scan_quality(flights: Sequence[FlightQuality]) -> ScanQuality:
    """Combine all flights of a scan: the worst light wins, hints are deduplicated in order.

    With several flights, weak texture or fast turns also endanger the connection between
    the flights (KAN-99): then the doorway hint is added.
    """
    hints: dict[str, None] = {}
    for flight in flights:
        for hint in flight.hints:
            hints.setdefault(hint, None)
    risky = (
        c is not None and c.light is not TrafficLight.GREEN
        for flight in flights
        for c in (flight.texture, flight.turning)
    )
    if len(flights) > 1 and any(risky):
        hints.setdefault(HINT_DOORWAYS_TWICE, None)
    return ScanQuality(
        overall=worst([flight.overall for flight in flights]),
        flights={flight.flight_id: flight.overall for flight in flights},
        hints=list(hints),
    )
