# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remaining-time estimate of pipeline jobs (KAN-53).

The stages report no progress of their own, so the queue estimates each stage when it starts:
``fixed_s + per_video_s * video seconds`` from ``server.eta`` of the job's profile, times the
median ratio of measured to estimated runtime of earlier successful runs with the same profile
in the workspace (manifest ``started``/``finished``). Without history the factor is 1.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from dronescan.capture.scan import SCAN_FILE, FlightMeta, ScanError, ScanMeta, load_scan
from dronescan.common.config import StageEta
from dronescan.common.stage import MANIFEST_NAME, load_manifest


def video_seconds(meta: ScanMeta, until: datetime | None = None) -> float:
    """Total video length of the scan; ``until``: only flights added up to then."""
    flights: list[FlightMeta] = [f for f in meta.flights if until is None or f.added <= until]
    return sum(flight.duration_s for flight in flights)


def _start_value(model: StageEta, seconds: float) -> float:
    return model.fixed_s + model.per_video_s * seconds


def _ratios(workspace: Path, stage: str, profile: str, model: StageEta) -> list[float]:
    """Measured / estimated runtime of every earlier ok run of ``stage`` with ``profile``."""
    ratios: list[float] = []
    for scan_file in workspace.glob(f"*/{SCAN_FILE}"):
        scan_dir = scan_file.parent
        manifest = load_manifest(scan_dir / stage / MANIFEST_NAME)
        if manifest is None or manifest.status != "ok" or manifest.profile != profile:
            continue
        try:
            meta = load_scan(scan_dir)
        except ScanError:
            continue
        predicted = _start_value(model, video_seconds(meta, until=manifest.started))
        measured = (manifest.finished - manifest.started).total_seconds()
        if predicted > 0 and measured > 0:
            ratios.append(measured / predicted)
    return ratios


def estimate_stages(
    workspace: Path,
    scan_id: str,
    stages: Sequence[str],
    profile: str,
    models: Mapping[str, StageEta],
) -> list[float | None]:
    """Estimated seconds per stage of ``scan_id``; None for a stage without start values."""
    try:
        seconds = video_seconds(load_scan(workspace / scan_id))
    except ScanError:  # deleted meanwhile
        return [None] * len(stages)
    estimates: list[float | None] = []
    for stage in stages:
        model = models.get(stage)
        if model is None:
            estimates.append(None)
            continue
        ratios = _ratios(workspace, stage, profile, model)
        factor = statistics.median(ratios) if ratios else 1.0
        estimates.append(_start_value(model, seconds) * factor)
    return estimates


def remaining_s(estimates: Sequence[float | None], index: int) -> float | None:
    """Seconds from the start of stage ``index`` to the end of the job; None if unknown."""
    known = [e for e in estimates[index:] if e is not None]
    return sum(known) if known else None
