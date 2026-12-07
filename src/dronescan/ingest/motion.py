# SPDX-License-Identifier: AGPL-3.0-or-later
"""Turning speed between consecutive analysis frames (KAN-99, numpy, CPU).

Phase correlation of two small grey frames gives their image shift; with the field of view
(along the long image edge) this becomes an angular speed in °/s. A turn (or a fast sideways
move close to a wall) shifts the whole image, a forward flight hardly does. Without a clear
correlation peak the two frames no longer share enough of the view: SfM cannot connect them
either.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from dronescan.ingest.sharpness import Thumbnail


@dataclass(frozen=True)
class Shift:
    """Image shift from one frame to the next, in pixels of the compared thumbnails."""

    dy: float
    dx: float
    peak: float  # height of the correlation peak: 1 = same view shifted, ~0 = unrelated
    height: int
    width: int


def phase_correlation(first: Thumbnail, second: Thumbnail) -> Shift:
    """Shift that moves ``first`` onto ``second`` (positive dx: content moved right)."""
    rows, cols = first.shape
    window = np.outer(np.hanning(rows), np.hanning(cols)).astype(np.float32)
    a = np.fft.rfft2((first - first.mean()) * window)
    b = np.fft.rfft2((second - second.mean()) * window)
    cross = b * np.conj(a)
    cross /= np.abs(cross) + 1e-9
    surface = np.fft.irfft2(cross, s=(rows, cols))
    index = int(np.argmax(surface))
    y, x = divmod(index, cols)
    dy = y - rows if y > rows // 2 else y
    dx = x - cols if x > cols // 2 else x
    peak = float(surface.flat[index])
    return Shift(dy=float(dy), dx=float(dx), peak=peak, height=rows, width=cols)


def field_of_view_deg(edge_px: float, focal_px: float) -> float:
    """Angle covered by an image edge of ``edge_px`` pixels (pinhole camera)."""
    return math.degrees(2 * math.atan(edge_px / (2 * focal_px)))


def angular_speed(shift: Shift, seconds: float, fov_deg: float) -> float:
    """°/s of the view; ``fov_deg`` spans the long image edge (portrait or landscape alike).

    Linear in the pixel shift: exact enough for the small steps between analysis frames.
    """
    degrees = math.hypot(shift.dx, shift.dy) * fov_deg / max(shift.height, shift.width)
    return degrees / seconds if seconds > 0 else 0.0


@dataclass(frozen=True)
class TurnStats:
    """Turning of one flight: how often too fast or without overlap, and when."""

    measured: int  # frame pairs with enough texture in both frames
    fast: int  # of those: faster than the limit or no common view
    p90_deg_s: float | None
    ranges: list[tuple[float, float]]  # video time (s) of the fast passages, merged


def assess_turns(
    times: Sequence[float],
    shifts: Sequence[Shift | None],
    *,
    fov_deg: float,
    max_deg_s: float,
    min_peak: float,
    merge_gap_s: float,
) -> TurnStats:
    """``shifts[i]`` compares frame ``i - 1`` with frame ``i`` (None: not measurable)."""
    speeds: list[float] = []
    flagged: list[tuple[float, float]] = []
    lost = 0
    for index, shift in enumerate(shifts):
        if shift is None or index == 0:
            continue
        start, end = times[index - 1], times[index]
        if shift.peak < min_peak:
            flagged.append((start, end))
            lost += 1
            continue
        speed = angular_speed(shift, end - start, fov_deg)
        speeds.append(speed)
        if speed > max_deg_s:
            flagged.append((start, end))
    ranges = merge_passages(flagged, merge_gap_s)
    measured = len(speeds) + lost
    p90 = float(np.percentile(speeds, 90)) if speeds else None
    return TurnStats(measured=measured, fast=len(flagged), p90_deg_s=p90, ranges=ranges)


def merge_passages(
    intervals: Sequence[tuple[float, float]], merge_gap_s: float
) -> list[tuple[float, float]]:
    """Join time intervals (in temporal order) that are at most ``merge_gap_s`` apart."""
    passages: list[tuple[float, float]] = []
    for start, end in intervals:
        if passages and start - passages[-1][1] <= merge_gap_s:
            passages[-1] = (passages[-1][0], max(end, passages[-1][1]))
        else:
            passages.append((start, end))
    return passages
