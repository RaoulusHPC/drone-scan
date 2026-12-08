# SPDX-License-Identifier: AGPL-3.0-or-later
"""Benchmark suite on reference rooms (KAN-27, US-012): ``make bench``.

``python -m dronescan.common.bench`` runs the real CLI stages (ingest, sfm, recon, compress) per
reference room and measures the quality goals Q-1 to Q-7 (docs/architektur.md): runtime, peak
VRAM, registered frames, scale error, PSNR/SSIM, search hits in the top 3. Results go to
``workspace/bench/<run>/`` as ``bench.json``, ``bench.csv`` and ``report.md``, compared with the
previous run of the same profile on the same GPU.

* Rooms: ``tests/bench/bench.yaml`` (released clips only, plus the quality thresholds) and the
  gitignored ``data/bench/rooms.local.yaml`` for private recordings. Reports and logs name rooms
  only by id and category: no file names, paths, frames or renderings.
* Metrics of stages that do not exist yet (AprilTag scale KAN-37, search EP-07) are ``n/a``;
  they are read from the manifests as soon as the stages write them.
* GPU: the device of ``DRONESCAN_GPU_DEVICE`` (``make bench GPU=1``: RTX 2070 SUPER). Before
  every room ``nvidia-smi`` must show no compute process on it, else ``bench.gpu_busy``. On the
  display GPU only processes from ``gpu_busy_min_mib`` on count: smaller ones are desktop
  processes (browser, system monitor). The GPU lock is per card (KAN-92), so a stage only waits
  for a job on the same GPU: the bench waits up to ``gpu_lock_timeout_s`` and subtracts the
  wait (``gpu_lock_wait_s`` in the manifest) from the stage runtime.
* Q-1 on the target hardware is estimated from the FP32 throughput of the measuring GPU
  (``gpu_fp32_tflops``); the report marks it as an estimate.
* Training curve: ``--eval-at`` sets ``splat.eval_at``, so one training run yields the held-out
  PSNR/SSIM at several iteration counts.
* Phone scenes (KAN-96): ``--variants sh1,sh3,op0.002-sh2`` sets ``splat.eval_variants``; the
  trainer measures the held-out PSNR/SSIM of each scene as stage ``compress`` would write it
  (SPZ-quantised). ``--gaussians`` overrides the training cap ``splat.max_gaussians``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dronescan.capture.scan import ScanError, load_scan
from dronescan.common import error_catalog as catalog
from dronescan.common.config import ProfileError, load_settings
from dronescan.common.progress import progress_file, read_progress
from dronescan.common.stage import MANIFEST_NAME, Manifest, load_manifest
from dronescan.recon.job import RAW_FIELDS, SceneVariant, VariantEvaluation
from dronescan.server.eta import (
    REPLAY_TOLERANCE,
    EtaTrace,
    StageTrace,
    TraceSample,
    max_deviation,
    replay,
)

CONFIG_DEFAULT = "tests/bench/bench.yaml"
LOCAL_ROOMS_DEFAULT = "data/bench/rooms.local.yaml"
OUT_DEFAULT = "workspace/bench"
STAGES = ("ingest", "sfm", "recon", "compress")
SEARCH_STAGE = "search"  # EP-07: read when it exists
MIB = 1024 * 1024
NA = "n/a"
PROGRESS_SAMPLE_S = 2.0  # progress files are read this often during a stage (KAN-93)
LFS_POINTER_MAX_BYTES = 1024  # a Git LFS pointer instead of the clip is a few hundred bytes

Category = Literal[
    "sample", "hell_texturiert", "weisse_waende", "spiegel", "keller", "treppenhaus", "wohnung"
]
Verdict = Literal["ok", "verfehlt", "n/a"]

log = structlog.get_logger(__name__)


class BenchError(Exception):
    """A user-facing (German) error with its catalog code."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# --- configuration -------------------------------------------------------------------------
class Room(BaseModel):
    """One reference room. ``clip`` is relative to the repository root (or absolute, local)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    category: Category
    clip: str
    area_m2: float | None = Field(default=None, gt=0)
    tag_edge_m: float | None = Field(default=None, gt=0, description="AprilTag edge (Q-4).")
    search_items: list[str] = Field(default=[], description="Placed objects (Q-5).")
    overrides: dict[str, int | float | str] = Field(
        default={}, description="splat profile values for this room (DRONESCAN_SPLAT__<NAME>)."
    )


class Quality(BaseModel):
    """Thresholds of the quality goals (docs/architektur.md, section 10)."""

    model_config = ConfigDict(extra="forbid")

    q1_max_minutes_60m2: float = Field(gt=0)
    q2_max_peak_vram_mib: float = Field(gt=0)
    q3_min_registration_ratio: float = Field(gt=0, le=1)
    q4_max_scale_error_pct: float = Field(gt=0)
    q5_min_top3_ratio: float = Field(gt=0, le=1)
    q6_max_search_seconds: float = Field(gt=0)
    q7_max_gaussians: int = Field(gt=0)
    q1_reference_m2: float = Field(gt=0)


class BenchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    profile: str
    display_gpu_index: int = Field(ge=0, description="GPU that also drives the desktop.")
    gpu_busy_min_mib: int = Field(
        gt=0,
        description="On the display GPU a compute process with this much VRAM makes it busy.",
    )
    gpu_lock_timeout_s: int = Field(
        gt=0, description="Stages wait this long for the machine-wide GPU lock (KAN-80)."
    )
    target_gpu: str = Field(description="Target hardware of Q-1 (key of gpu_fp32_tflops).")
    gpu_fp32_tflops: dict[str, float] = Field(
        description="FP32 throughput per GPU model (spec sheets): Q-1 estimate for target_gpu."
    )
    quality: Quality
    rooms: list[Room]


class LocalRooms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rooms: list[Room]


def load_config(path: Path, local: Path | None) -> BenchConfig:
    """Shared config plus the private rooms of ``local`` (if it exists); ids must be unique."""
    try:
        config = BenchConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        if local is not None and local.is_file():
            extra = LocalRooms.model_validate(yaml.safe_load(local.read_text(encoding="utf-8")))
            config = config.model_copy(update={"rooms": [*config.rooms, *extra.rooms]})
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        # no message details: they could quote private clip paths
        raise BenchError(
            f"Raumliste ungültig ({type(exc).__name__}).", "bench.room_failed"
        ) from exc
    ids = [room.id for room in config.rooms]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise BenchError(f"Raum-Ids doppelt: {', '.join(duplicates)}.", "bench.room_failed")
    return config


# --- GPU -----------------------------------------------------------------------------------
Runner = Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[str]]


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, capture_output=True, text=True, check=False, env={**os.environ, **env}
    )


def gpu_info(index: int, run: Runner = _run) -> tuple[str, list[int]]:
    """Name of GPU ``index`` (PCI bus order) and the VRAM (MiB) of compute processes on it."""
    try:
        gpus = run(["nvidia-smi", "--query-gpu=index,pci.bus_id,name", "--format=csv,noheader"], {})
        apps = run(
            [
                "nvidia-smi",
                "--query-compute-apps=gpu_bus_id,used_memory",
                "--format=csv,noheader,nounits",
            ],
            {},
        )
    except OSError as exc:
        raise BenchError(catalog.cause("common.gpu_unavailable"), "common.gpu_unavailable") from exc
    if gpus.returncode != 0 or apps.returncode != 0:
        raise BenchError(catalog.cause("common.gpu_unavailable"), "common.gpu_unavailable")
    bus, name = None, ""
    for line in gpus.stdout.splitlines():
        fields = [f.strip() for f in line.split(",")]
        if len(fields) >= 3 and fields[0] == str(index):
            bus, name = fields[1].lower(), fields[2]
    if bus is None:
        raise BenchError(f"GPU {index} nicht gefunden.", "common.gpu_unavailable")
    used = []
    for line in apps.stdout.splitlines():
        fields = [f.strip() for f in line.split(",")]
        if len(fields) >= 2 and fields[0].lower() == bus and fields[1].isdigit():
            used.append(int(fields[1]))
    return name, used


def target_factor(gpu_name: str, config: BenchConfig) -> float | None:
    """Runtime factor from the measuring GPU to the target GPU (FP32 throughput ratio).

    The longest matching model name wins ("RTX 2070 SUPER" before "RTX 2070"). The factor is
    applied to the whole runtime, also to the CPU parts (ingest, COLMAP mapper): a rough
    estimate that rather overstates the gain of a faster GPU.
    """
    target = config.gpu_fp32_tflops.get(config.target_gpu)
    matches = [m for m in config.gpu_fp32_tflops if m.lower() in gpu_name.lower()]
    if not target or not matches:
        return None
    return config.gpu_fp32_tflops[max(matches, key=len)] / target


def require_free_gpu(index: int, config: BenchConfig, run: Runner = _run) -> str:
    """The GPU's name; ``bench.gpu_busy`` if a compute process uses it. On the display GPU
    only processes from ``gpu_busy_min_mib`` on count (desktop processes are smaller)."""
    name, used = gpu_info(index, run)
    threshold = config.gpu_busy_min_mib if index == config.display_gpu_index else 0
    busy = [mib for mib in used if mib >= threshold]
    if busy:
        log.warning("bench_gpu_busy", gpu=index, processes=len(busy), vram_mib=sum(busy))
        raise BenchError(catalog.cause("bench.gpu_busy"), "bench.gpu_busy")
    if used:
        log.info("bench_gpu_small_processes_ignored", gpu=index, processes=len(used))
    return name


# --- results -------------------------------------------------------------------------------
class StageMeasure(BaseModel):
    status: str
    seconds: float | None = None  # without the wait for the GPU lock
    lock_wait_s: float | None = None
    peak_vram_mib: float | None = None  # process total incl. CUDA context; None: not measured
    error_code: str | None = None
    hints: list[str] = []


class RoomResult(BaseModel):
    id: str
    category: Category
    area_m2: float | None = None
    ok: bool = False
    failed_stage: str | None = None
    error_code: str | None = None
    stages: dict[str, StageMeasure] = {}
    total_seconds: float | None = None
    keyframes: int | None = None
    registered: int | None = None
    registration_ratio: float | None = None
    reproj_error_px: float | None = None
    points: int | None = None
    psnr_db: float | None = None
    ssim: float | None = None
    iterations: int | None = None
    gaussians_trained: int | None = None
    gaussians_out: int | None = None
    spz_mib: float | None = None
    scale_error_pct: float | None = None
    search_top3_ratio: float | None = None
    search_seconds: float | None = None
    curve: list[dict[str, Any]] = []
    variants: list[VariantEvaluation] = []  # phone scenes (KAN-96)
    variants_error: str | None = None
    oom_retry: bool = False  # recon trained again with the smaller oom_retry_* values
    eta_trace: EtaTrace | None = None  # progress over time, numbers only (KAN-93)
    eta_max_deviation: float | None = None  # replayed remaining time, from 25 % on
    # capture quality ampel of ingest (KAN-99); the bench always processes red rooms anyway
    quality: str | None = None  # overall light: grün, gelb, rot
    quality_accepted: bool = False  # red, processed anyway
    weak_texture_ratio: float | None = None  # worst flight: share of frames with weak texture
    fast_turn_ratio: float | None = None  # worst flight: share of pairs turned too fast


class BenchRun(BaseModel):
    run_id: str
    started: datetime
    commit: str
    gpu_index: int
    gpu_name: str
    gpu_factor: float | None = None  # runtime on target_gpu = runtime x factor (estimate)
    config_version: int = 0
    profile: str
    vram_limit_gb: float | None
    eval_at: list[int] = []
    iterations: int | None = None
    max_gaussians: int | None = None  # training cap override (KAN-96)
    variants: list[SceneVariant] = []
    rooms: list[RoomResult] = []


def _number(metrics: dict[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _integer(metrics: dict[str, Any], key: str) -> int | None:
    value = _number(metrics, key)
    return None if value is None else int(value)


def _process_peak(stage: str, manifest: Manifest) -> float | None:
    """Peak incl. CUDA context; recon's allocator fallback leaves it out and is too low."""
    if stage == "recon" and manifest.metrics.get("peak_vram_source") != "process":
        return None
    return manifest.peak_vram_mb


def _collect_quality(scan: Path, ingest: Manifest, result: RoomResult) -> None:
    """Ampel of the scan and the worst texture/turning values of its flights (KAN-99)."""
    quality = ingest.metrics.get("quality")
    if not isinstance(quality, dict):
        return
    overall = quality.get("overall")
    result.quality = overall if isinstance(overall, str) else None
    result.quality_accepted = quality.get("accepted") is True
    values: dict[str, list[float]] = {"texture": [], "turning": []}
    for path in sorted((scan / "ingest").glob("f*/quality.json")):
        try:
            flight = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for criterion, found in values.items():
            value = (flight.get(criterion) or {}).get("value")
            if isinstance(value, int | float):
                found.append(float(value))
    result.weak_texture_ratio = max(values["texture"], default=None)
    result.fast_turn_ratio = max(values["turning"], default=None)


def collect(scan: Path, result: RoomResult, seconds: dict[str, float]) -> RoomResult:
    """Fill ``result`` from the stage manifests of ``scan`` (wall time per stage measured)."""
    manifests: dict[str, Manifest] = {}
    for stage in (*STAGES, SEARCH_STAGE):
        manifest = load_manifest(scan / stage / MANIFEST_NAME)
        if manifest is not None:
            manifests[stage] = manifest
            wait = _number(manifest.metrics, "gpu_lock_wait_s")
            wall = seconds.get(stage)
            result.stages[stage] = StageMeasure(
                status=manifest.status,
                seconds=None if wall is None else round(max(wall - (wait or 0.0), 0.0), 1),
                lock_wait_s=wait,
                peak_vram_mib=_process_peak(stage, manifest),
                error_code=manifest.error_code,
                hints=list(manifest.hints),
            )
    if (ingest := manifests.get("ingest")) is not None:
        _collect_quality(scan, ingest, result)
    if (sfm := manifests.get("sfm")) is not None:
        m = sfm.metrics
        result.keyframes = _integer(m, "keyframes")
        result.registered = _integer(m, "registered_images")
        result.registration_ratio = _number(m, "registration_ratio")
        result.reproj_error_px = _number(m, "mean_reprojection_error_px")
        result.points = _integer(m, "points")
        result.scale_error_pct = _number(m, "scale_error_pct")  # AprilTag stage (KAN-37)
    if (recon := manifests.get("recon")) is not None:
        m = recon.metrics
        result.psnr_db, result.ssim = _number(m, "psnr_db"), _number(m, "ssim")
        result.iterations = _integer(m, "iterations")
        result.gaussians_trained = _integer(m, "gaussians")
        result.curve = list(m.get("curve", []))
        result.oom_retry = m.get("oom_retry") is True
        error = m.get("variants_error")
        result.variants_error = error if isinstance(error, str) else None
        try:
            result.variants = [VariantEvaluation.model_validate(v) for v in m.get("variants", [])]
        except ValidationError:
            log.warning("bench_variants_unreadable")
    if (compress := manifests.get("compress")) is not None:
        m = compress.metrics
        result.gaussians_out = _integer(m, "gaussians_out")
        spz = _number(m, "spz_bytes")
        result.spz_mib = round(spz / MIB, 2) if spz is not None else None
    if (search := manifests.get(SEARCH_STAGE)) is not None:  # EP-07
        result.search_top3_ratio = _number(search.metrics, "top3_ratio")
        result.search_seconds = _number(search.metrics, "query_seconds")
    measured = [m.seconds for m in result.stages.values() if m.seconds is not None]
    result.total_seconds = round(sum(measured), 1) if measured else None
    return result


GPU_STAGES = ("sfm", "recon")  # their peaks must be measured for Q-2


def peak_vram(result: RoomResult) -> float | None:
    """Highest process peak; None if a GPU stage that ran has no process measurement."""
    ran = [result.stages[s] for s in GPU_STAGES if s in result.stages]
    if not ran or any(m.peak_vram_mib is None for m in ran):
        return None
    peaks = [m.peak_vram_mib for m in result.stages.values() if m.peak_vram_mib is not None]
    return max(peaks)


def judge(
    result: RoomResult, quality: Quality, gpu_factor: float | None = None
) -> dict[str, tuple[Verdict, str]]:
    """Verdict and measured value per quality goal; ``n/a`` when it cannot be measured yet.

    Q-1 is the runtime projected linearly to the reference area and, with ``gpu_factor``, from
    the measuring GPU to the target GPU (an estimate; without the factor: n/a).
    """

    def check(value: float | None, ok: Callable[[float], bool], text: str) -> tuple[Verdict, str]:
        if value is None:
            return "n/a", NA
        return ("ok" if ok(value) else "verfehlt"), text.format(value)

    projected = None
    if result.area_m2 and result.total_seconds is not None and result.ok and gpu_factor:
        scaled = result.total_seconds * quality.q1_reference_m2 / result.area_m2
        projected = scaled * gpu_factor / 60
    return {
        "Q-1": check(projected, lambda v: v <= quality.q1_max_minutes_60m2, "{:.0f} min"),
        "Q-2": check(peak_vram(result), lambda v: v <= quality.q2_max_peak_vram_mib, "{:.0f} MiB"),
        "Q-3": check(
            result.registration_ratio,
            lambda v: v >= quality.q3_min_registration_ratio,
            "{:.0%}",
        ),
        "Q-4": check(
            result.scale_error_pct, lambda v: v <= quality.q4_max_scale_error_pct, "{:.1f} %"
        ),
        "Q-5": check(result.search_top3_ratio, lambda v: v >= quality.q5_min_top3_ratio, "{:.0%}"),
        "Q-6": check(
            result.search_seconds, lambda v: v < quality.q6_max_search_seconds, "{:.1f} s"
        ),
        "Q-7": check(
            None if result.gaussians_out is None else float(result.gaussians_out),
            lambda v: v <= quality.q7_max_gaussians,
            "{:,.0f} Gaussians",
        ),
    }


# --- report --------------------------------------------------------------------------------
CSV_FIELDS = [
    "room",
    "category",
    "ok",
    "failed_stage",
    "error_code",
    "total_s",
    *[f"{stage}_s" for stage in STAGES],
    "peak_vram_mib",
    "keyframes",
    "registered",
    "registration_ratio",
    "reproj_error_px",
    "points",
    "psnr_db",
    "ssim",
    "iterations",
    "gaussians_trained",
    "gaussians_out",
    "spz_mib",
    "scale_error_pct",
    "search_top3_ratio",
    "search_s",
    "quality",
    "quality_accepted",
    "weak_texture_ratio",
    "fast_turn_ratio",
]


def _csv_row(result: RoomResult) -> dict[str, Any]:
    row: dict[str, Any] = {
        "room": result.id,
        "category": result.category,
        "ok": result.ok,
        "failed_stage": result.failed_stage or "",
        "error_code": result.error_code or "",
        "total_s": result.total_seconds,
        "peak_vram_mib": peak_vram(result),
        "keyframes": result.keyframes,
        "registered": result.registered,
        "registration_ratio": result.registration_ratio,
        "reproj_error_px": result.reproj_error_px,
        "points": result.points,
        "psnr_db": result.psnr_db,
        "ssim": result.ssim,
        "iterations": result.iterations,
        "gaussians_trained": result.gaussians_trained,
        "gaussians_out": result.gaussians_out,
        "spz_mib": result.spz_mib,
        "scale_error_pct": result.scale_error_pct,
        "search_top3_ratio": result.search_top3_ratio,
        "search_s": result.search_seconds,
        "quality": result.quality,
        "quality_accepted": result.quality_accepted,
        "weak_texture_ratio": result.weak_texture_ratio,
        "fast_turn_ratio": result.fast_turn_ratio,
    }
    for stage in STAGES:
        measure = result.stages.get(stage)
        row[f"{stage}_s"] = measure.seconds if measure else None
    return {k: (NA if v is None else v) for k, v in row.items()}


def to_csv(run: BenchRun) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for result in run.rooms:
        writer.writerow(_csv_row(result))
    return buffer.getvalue()


def _share(value: float | None) -> str:
    return NA if value is None else f"{value:.0%}"


def _fmt(value: float | int | None, digits: int = 1) -> str:
    if value is None:
        return NA
    return f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def _delta(now: float | int | None, before: float | int | None, digits: int = 1) -> str:
    if now is None or before is None:
        return ""
    diff = float(now) - float(before)
    return f" ({diff:+.{digits}f})" if abs(diff) >= 10**-digits / 2 else " (±0)"


def _cell(now: float | int | None, before: float | int | None, digits: int) -> str:
    """Value with its difference to the previous run, e.g. ``1000 (-100)``."""
    return f"{_fmt(now, digits)}{_delta(now, before, digits)}"


def to_markdown(run: BenchRun, quality: Quality, previous: BenchRun | None) -> str:
    """German report; rooms by id and category only."""
    before = {r.id: r for r in previous.rooms} if previous else {}
    lines = [
        f"# Benchmark {run.run_id}",
        "",
        f"- Commit `{run.commit}`, Profil `{run.profile}`, GPU {run.gpu_index}: {run.gpu_name}",
        f"- VRAM-Grenze (Allocator): {_fmt(run.vram_limit_gb)} GiB",
    ]
    if run.iterations is not None:
        lines.append(f"- Trainingsiterationen (Override): {run.iterations}")
    if run.eval_at:
        lines.append(f"- Zwischenauswertungen bei: {', '.join(map(str, run.eval_at))}")
    if run.max_gaussians is not None:
        lines.append(f"- Gaussian-Grenze im Training (Override): {run.max_gaussians:,}")
    lines.append(
        f"- Vergleich mit Lauf {previous.run_id} (Werte in Klammern: Differenz)"
        if previous
        else "- Kein früherer Lauf mit gleichem Profil und gleicher GPU: kein Vergleich."
    )
    lines += [
        "- Q-1 ist eine **Schätzung**: Gesamtlaufzeit linear auf "
        f"{quality.q1_reference_m2:.0f} m² hochgerechnet und mit dem Verhältnis der FP32-Leistung "
        f"(Faktor {_fmt(run.gpu_factor, 2)}) von der GPU oben auf die Zielhardware übertragen; "
        "gemessen wurde nicht auf der Zielhardware RTX 2060. Ohne Fläche oder bekannte GPU: n/a.",
        "- Laufzeiten ohne Wartezeit auf die GPU-Sperre (anderer GPU-Job auf dem Rechner).",
        "- Q-4 (Maßstab, KAN-37), Q-5/Q-6 (Suche, EP-07): n/a, bis die Stufen existieren. "
        "Q-7 prüft hier nur die Gaussian-Grenze; die Bildrate misst der Viewer.",
        "",
        "## Messwerte",
        "",
        "| Raum | Kategorie | Status | Gesamt s | Peak MiB | registriert | Reproj px "
        "| PSNR dB | SSIM | Gaussians | SPZ MiB |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    failures: list[str] = []
    for r in run.rooms:
        b = before.get(r.id)
        status = "ok" if r.ok else f"Fehler in {r.failed_stage} ({r.error_code or '?'})"
        if not r.ok and r.failed_stage in r.stages:
            # hints are catalog texts (stage contract: no paths, no personal data)
            failures.extend(f"{r.id}: {hint}" for hint in r.stages[r.failed_stage].hints)
        registered = (
            f"{r.registered}/{r.keyframes}" if r.registered is not None and r.keyframes else NA
        )
        cells = [
            _cell(r.total_seconds, b.total_seconds if b else None, 0),
            _cell(peak_vram(r), peak_vram(b) if b else None, 0),
            registered,
            _cell(r.reproj_error_px, b.reproj_error_px if b else None, 2),
            _cell(r.psnr_db, b.psnr_db if b else None, 2),
            _cell(r.ssim, b.ssim if b else None, 3),
            _fmt(r.gaussians_out),
            _fmt(r.spz_mib, 1),
        ]
        lines.append(f"| {r.id} | {r.category} | {status} | " + " | ".join(cells) + " |")
    if failures:
        lines += ["", "## Hinweise der fehlgeschlagenen Stufen", ""]
        lines += [f"- {hint}" for hint in failures]
    lines += [
        "",
        "## Qualitätsziele",
        "",
        "| Raum | " + " | ".join(f"Q-{i}" for i in range(1, 8)) + " |",
    ]
    lines.append("|---|" + "---|" * 7)
    marks = {"ok": "✅", "verfehlt": "❌", "n/a": "–"}
    for r in run.rooms:
        verdicts = judge(r, quality, run.gpu_factor)
        cells = [f"{marks[v]} {text}".strip() for v, text in verdicts.values()]
        lines.append(f"| {r.id} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "## Aufnahmequalität (ingest, KAN-99)",
        "",
        "Die Bench verarbeitet rote Räume trotzdem (`ingest --accept-quality`), damit alle "
        "Stufen gemessen werden. Anteile: schlechtester Flug.",
        "",
        "| Raum | Ampel | wenig Struktur | zu schnell gedreht | trotz Rot verarbeitet |",
        "|---|---|---|---|---|",
    ]
    for r in run.rooms:
        accepted = "ja" if r.quality_accepted else ("nein" if r.quality else NA)
        lines.append(
            f"| {r.id} | {r.quality or NA} | {_share(r.weak_texture_ratio)} "
            f"| {_share(r.fast_turn_ratio)} | {accepted} |"
        )
    lines += ["", "## Laufzeit je Stufe (s)", "", "| Raum | " + " | ".join(STAGES) + " |"]
    lines.append("|---|" + "---|" * len(STAGES))
    for r in run.rooms:
        cells = [_fmt(r.stages[s].seconds, 0) if s in r.stages else NA for s in STAGES]
        lines.append(f"| {r.id} | " + " | ".join(cells) + " |")
    timed = [r for r in run.rooms if r.eta_trace is not None]
    if timed:
        lines += [
            "",
            "## Restzeit-Genauigkeit (KAN-93)",
            "",
            "Aufgezeichneter Fortschritt, nachgespielt durch die Schätzung des Servers ohne "
            "frühere Läufe: größte Abweichung der angezeigten von der tatsächlichen Restzeit ab "
            f"25 % der Laufzeit (Ziel ±{REPLAY_TOLERANCE:.0%}, mindestens ±1 min).",
            "",
            "| Raum | max. Abweichung | Ziel |",
            "|---|---|---|",
        ]
        for r in timed:
            deviation = r.eta_max_deviation
            ok = deviation is not None and deviation <= REPLAY_TOLERANCE
            shown = NA if deviation is None else f"{deviation:.0%}"
            lines.append(f"| {r.id} | {shown} | {'✅' if ok else '❌'} |")
    curves = [r for r in run.rooms if r.curve]
    if curves:
        lines += [
            "",
            "## Trainingskurve (Holdout)",
            "",
            "| Raum | Iterationen | PSNR dB | SSIM | Gaussians | s |",
            "|---|---|---|---|---|---|",
        ]
        for r in curves:
            for point in r.curve:
                lines.append(
                    f"| {r.id} | {point.get('step')} | {point.get('psnr_db')} "
                    f"| {point.get('ssim')} | {point.get('gaussians')} | {point.get('seconds')} |"
                )
    lines += variant_lines(run)
    return "\n".join(lines) + "\n"


def variant_lines(run: BenchRun) -> list[str]:
    """Report section of the phone scenes (KAN-96); empty without ``--variants``."""
    rooms = [r for r in run.rooms if r.variants or r.variants_error]
    if not rooms:
        return []
    settings = {v.name: v for v in run.variants}
    lines = [
        "",
        "## Handy-Szenen (Holdout nach SPZ-Quantisierung, KAN-96)",
        "",
        "Δ dB: Unterschied zum trainierten Modell (PLY, volles SH). Unterschiede unter etwa "
        "0,3 dB liegen im Rauschen (ADR-0015).",
        "",
        "| Raum | Variante | Opazität ≥ | Grenze | SH | Gaussians | SPZ MiB | PSNR dB | Δ dB "
        "| SSIM |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    notes = []
    for r in rooms:
        if r.oom_retry:
            notes.append(
                f"- {r.id}: Training mit den kleineren OOM-Ersatzwerten wiederholt, die "
                "Gaussian-Grenze oben gilt für diesen Raum nicht."
            )
        if r.variants_error:
            notes.append(f"- {r.id}: Messung abgebrochen ({r.variants_error}).")
        for v in r.variants:
            s = settings.get(v.name)
            delta = NA if r.psnr_db is None else f"{v.psnr_db - r.psnr_db:+.2f}"
            lines.append(
                f"| {r.id} | {v.name} | {s.min_opacity if s else NA} "
                f"| {f'{s.max_gaussians:,}' if s else NA} | {s.sh_degree if s else NA} "
                f"| {v.gaussians:,} | {v.spz_bytes / MIB:.1f} | {v.psnr_db:.2f} | {delta} "
                f"| {v.ssim:.3f} |"
            )
    return lines + ([""] + notes if notes else [])


def find_previous(out: Path, run: BenchRun) -> BenchRun | None:
    """The newest earlier comparable run: same profile, GPU (name), iteration and Gaussian cap
    overrides and config version (eval_at and variants only measure, so they may differ)."""
    candidates: list[BenchRun] = []
    for path in out.glob("*/bench.json"):
        try:
            other = BenchRun.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            continue
        if (
            other.run_id != run.run_id
            and other.started < run.started
            and (
                other.profile,
                other.gpu_name,
                other.iterations,
                other.max_gaussians,
                other.config_version,
            )
            == (run.profile, run.gpu_name, run.iterations, run.max_gaussians, run.config_version)
        ):
            candidates.append(other)
    return max(candidates, key=lambda r: r.started, default=None)


# --- running -------------------------------------------------------------------------------
def _cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    code = "from dronescan.cli import app; app()"
    return _run([sys.executable, "-c", code, *args], env)


def stage_environment(
    room: Room,
    eval_at: list[int],
    iterations: int | None,
    lock_timeout_s: int,
    max_gaussians: int | None = None,
    variants: list[SceneVariant] | None = None,
) -> dict[str, str]:
    env = {f"DRONESCAN_SPLAT__{k.upper()}": str(v) for k, v in room.overrides.items()}
    env["DRONESCAN_GPU__LOCK_TIMEOUT_S"] = str(lock_timeout_s)
    if iterations is not None:
        env["DRONESCAN_SPLAT__MAX_ITERATIONS"] = str(iterations)
    if max_gaussians is not None:
        env["DRONESCAN_SPLAT__MAX_GAUSSIANS"] = str(max_gaussians)
    if eval_at:
        env["DRONESCAN_SPLAT__EVAL_AT"] = json.dumps(eval_at)
    if variants:
        env["DRONESCAN_SPLAT__EVAL_VARIANTS"] = json.dumps([v.model_dump() for v in variants])
    return env


def parse_variants(text: str, profile: str) -> list[SceneVariant]:
    """``sh3,op0.002-sh2,cap1000000-sh1,raw-sh3``: phone scenes; unnamed values come from the
    ``compress`` settings of ``profile``. ``raw`` skips the SPZ quantisation, ``rawpos``,
    ``rawsh`` ... only that of one attribute (diagnosis), ``bits8`` sets the SH precision. The
    spec is the variant's name; ``-`` separates its parts, so opacities are decimals (op0.001,
    not op1e-3)."""
    try:
        base = load_settings(profile).compress
    except (ProfileError, ValueError) as exc:
        raise BenchError(f"Profil {profile} nicht ladbar.", "bench.room_failed") from exc
    keys = {"sh": "sh_degree", "op": "min_opacity", "cap": "max_gaussians"}
    variants: list[SceneVariant] = []
    for spec in (part.strip() for part in text.split(",")):
        if not spec:
            continue
        values: dict[str, Any] = base.model_dump()
        for token in spec.split("-"):
            if token.startswith("raw"):  # diagnosis: attributes without SPZ quantisation
                attribute = token[len("raw") :]
                if attribute and attribute not in RAW_FIELDS:
                    raise BenchError(
                        f"Variante {spec}: unbekannter Teil {token}.", "bench.invalid_variants"
                    )
                values.setdefault("raw", [])
                values["raw"] += [attribute] if attribute else list(RAW_FIELDS)
                continue
            if token.startswith("bits"):  # SH precision of all degrees, e.g. bits8
                values["sh1_bits"] = values["sh_rest_bits"] = token[len("bits") :]
                continue
            prefix = next((p for p in keys if token.startswith(p)), None)
            if prefix is None:
                raise BenchError(
                    f"Variante {spec}: unbekannter Teil {token}.", "bench.invalid_variants"
                )
            values[keys[prefix]] = token[len(prefix) :]
        try:
            variants.append(SceneVariant(name=spec, **values))
        except ValidationError as exc:
            raise BenchError(f"Variante {spec} ungültig.", "bench.invalid_variants") from exc
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise BenchError("Varianten doppelt.", "bench.invalid_variants")
    return variants


class ProgressRecorder:
    """Reads the progress file of a running stage every ``interval_s`` (KAN-93)."""

    def __init__(self, path: Path, interval_s: float | None = None) -> None:
        self._path = path
        self._interval_s = PROGRESS_SAMPLE_S if interval_s is None else interval_s
        self._started = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="bench-progress", daemon=True)
        self.samples: list[TraceSample] = []

    def _sample(self) -> None:
        progress = read_progress(self._path)
        if progress is None:
            return
        last = self.samples[-1] if self.samples else None
        if last is None or (last.phase, last.done, last.total) != (
            progress.phase,
            progress.done,
            progress.total,
        ):
            t = round(time.monotonic() - self._started, 1)
            self.samples.append(TraceSample(t=t, **progress.model_dump()))

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            self._sample()

    def __enter__(self) -> ProgressRecorder:
        self._path.unlink(missing_ok=True)  # left over from an earlier run
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join()


def eta_trace(
    scan: Path, result: RoomResult, profile: str, traces: list[StageTrace]
) -> EtaTrace | None:
    """The recorded run of ``scan`` for the remaining-time replay; None if incomplete."""
    try:
        video_s = sum(flight.duration_s for flight in load_scan(scan).flights)
    except ScanError:
        return None
    ingest = load_manifest(scan / "ingest" / MANIFEST_NAME)
    keyframes = _integer(ingest.metrics, "keyframes") if ingest else None
    stages = []
    for trace in traces:
        measured = result.stages.get(trace.stage)
        if measured is None or measured.seconds is None:
            return None
        wait = measured.lock_wait_s or 0.0  # samples count from the start of the computation
        samples = [s.model_copy(update={"t": max(0.0, s.t - wait)}) for s in trace.samples]
        stages.append(trace.model_copy(update={"seconds": measured.seconds, "samples": samples}))
    if result.iterations is None:
        return None
    return EtaTrace(
        profile=profile,
        gpu=None,
        video_s=video_s,
        keyframes=keyframes or result.keyframes,
        iterations=result.iterations,
        stages=stages,
    )


def eta_accuracy(trace: EtaTrace) -> float | None:
    """Largest deviation of the replayed remaining time from 25 % of the job on."""
    try:
        settings = load_settings(trace.profile)
    except (ProfileError, ValueError):
        return None
    return round(max_deviation(replay(trace, settings)), 3)


def run_room(
    root: Path,
    room: Room,
    work: Path,
    profile: str,
    env: dict[str, str],
    cli: Runner = _cli,
) -> RoomResult:
    """Create a scan for ``room`` below ``work``, run all stages, collect the metrics."""
    result = RoomResult(id=room.id, category=room.category, area_m2=room.area_m2)
    clip = Path(room.clip) if Path(room.clip).is_absolute() else root / room.clip
    if not clip.is_file() or clip.stat().st_size <= LFS_POINTER_MAX_BYTES:
        result.failed_stage, result.error_code = "clip", "bench.room_failed"
        log.error("bench_clip_missing", room=room.id)
        return result
    workspace = work / "ws"
    scan = workspace / room.id
    if cli(["scan", "create", room.id, "--workspace", str(workspace)], {}).returncode != 0:
        result.failed_stage, result.error_code = "scan", "bench.room_failed"
        return result
    if cli(["flight", "add", str(scan), str(clip), "--workspace", str(workspace)], {}).returncode:
        result.failed_stage, result.error_code = "flight", "bench.room_failed"
        return result
    seconds: dict[str, float] = {}
    traces: list[StageTrace] = []
    for stage in STAGES:
        started = time.monotonic()
        with ProgressRecorder(progress_file(scan / stage)) as recorder:
            # a red ampel must not hide the measurements of the later stages (KAN-99)
            accept = ["--accept-quality"] if stage == "ingest" else []
            proc = cli([stage, "--scan", str(scan), "--profile", profile, *accept], env)
        seconds[stage] = round(time.monotonic() - started, 1)
        traces.append(StageTrace(stage=stage, seconds=seconds[stage], samples=recorder.samples))
        log.info("bench_stage_done", room=room.id, stage=stage, code=proc.returncode)
        if proc.returncode != 0:
            collect(scan, result, seconds)
            manifest = load_manifest(scan / stage / MANIFEST_NAME)
            result.failed_stage = stage
            result.error_code = (manifest.error_code if manifest else None) or "bench.room_failed"
            log.error("bench_stage_failed", room=room.id, stage=stage, error_code=result.error_code)
            return result
    collect(scan, result, seconds)
    result.eta_trace = eta_trace(scan, result, profile, traces)
    result.ok = True
    return result


def keep_manifests(scan: Path, target: Path) -> None:
    """Keep the (small) manifests of a room for later analysis; the scan itself goes.

    Without ``inputs``: their keys are file names inside the scan.
    """
    target.mkdir(parents=True, exist_ok=True)
    for stage in (*STAGES, SEARCH_STAGE):
        manifest = load_manifest(scan / stage / MANIFEST_NAME)
        if manifest is not None:
            kept = manifest.model_copy(update={"inputs": {}})
            (target / f"{stage}.json").write_text(kept.model_dump_json(indent=2), "utf-8")


def git_commit(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "unknown"
    return proc.stdout.strip() or "unknown"


def _ints(text: str) -> list[int]:
    return sorted({int(part) for part in text.split(",") if part.strip()})


def main(argv: list[str] | None = None, cli: Runner = _cli, smi: Runner = _run) -> int:
    parser = argparse.ArgumentParser(description="Benchmark-Suite auf Referenzräumen (make bench).")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--local", type=Path, default=None, help="private rooms (gitignored)")
    parser.add_argument("--rooms", default="", help="comma-separated room ids (default: all)")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--eval-at", default="", help="e.g. 3000,5000,7500 (training curve)")
    parser.add_argument("--iterations", type=int, default=None, help="splat.max_iterations")
    parser.add_argument("--gaussians", type=int, default=None, help="splat.max_gaussians")
    parser.add_argument(
        "--variants", default="", help="phone scenes, e.g. sh1,sh3,op0.002-sh2 (KAN-96)"
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--keep", action="store_true", help="keep the scans (large)")
    args = parser.parse_args(argv)
    root: Path = args.root
    gpu_index = int(os.environ.get("DRONESCAN_GPU_DEVICE", "0"))
    limit = os.environ.get("DRONESCAN_VRAM_LIMIT_GB")
    try:
        config = load_config(
            args.config or root / CONFIG_DEFAULT, args.local or root / LOCAL_ROOMS_DEFAULT
        )
        wanted = {r for r in args.rooms.split(",") if r}
        rooms = [room for room in config.rooms if not wanted or room.id in wanted]
        if wanted - {room.id for room in rooms}:
            raise BenchError(
                f"Unbekannte Raum-Ids: {', '.join(sorted(wanted - {r.id for r in rooms}))}.",
                "bench.room_failed",
            )
        profile = args.profile or config.profile
        variants = parse_variants(args.variants, profile)
        gpu_name = require_free_gpu(gpu_index, config, smi)
    except BenchError as exc:
        print(f"Benchmark abgebrochen ({exc.code}): {exc}", file=sys.stderr)
        for hint in catalog.hints(exc.code):
            print(hint, file=sys.stderr)
        return 1
    started = datetime.now(UTC)
    run = BenchRun(
        run_id=started.strftime("%Y%m%d-%H%M%S"),
        started=started,
        commit=git_commit(root),
        gpu_index=gpu_index,
        gpu_name=gpu_name,
        gpu_factor=target_factor(gpu_name, config),
        config_version=config.version,
        profile=profile,
        vram_limit_gb=float(limit) if limit else None,
        eval_at=_ints(args.eval_at),
        iterations=args.iterations,
        max_gaussians=args.gaussians,
        variants=variants,
    )
    out: Path = args.out or root / OUT_DEFAULT
    run_dir = out / run.run_id
    suffix = 1
    while run_dir.exists():  # two runs in the same second
        suffix += 1
        run.run_id = f"{started.strftime('%Y%m%d-%H%M%S')}-{suffix}"
        run_dir = out / run.run_id
    run_dir.mkdir(parents=True)
    busy = False
    for room in rooms:
        try:
            # before every room: the GPU may have been taken meanwhile
            require_free_gpu(gpu_index, config, smi)
        except BenchError as exc:
            print(f"Benchmark abgebrochen ({exc.code}) vor Raum {room.id}: {exc}", file=sys.stderr)
            busy = True
            break
        log.info("bench_room_started", room=room.id, category=room.category)
        work = run_dir / "rooms" / room.id
        env = stage_environment(
            room,
            run.eval_at,
            run.iterations,
            config.gpu_lock_timeout_s,
            run.max_gaussians,
            run.variants,
        )
        result = run_room(root, room, work, run.profile, env, cli)
        if result.eta_trace is not None:
            result.eta_trace.gpu = gpu_name
            result.eta_max_deviation = eta_accuracy(result.eta_trace)
        keep_manifests(work / "ws" / room.id, run_dir / "manifests" / room.id)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        run.rooms.append(result)
        (run_dir / "bench.json").write_text(run.model_dump_json(indent=2), encoding="utf-8")
    if not args.keep:
        shutil.rmtree(run_dir / "rooms", ignore_errors=True)  # only the emptied scan folders
    previous = find_previous(out, run)
    (run_dir / "bench.json").write_text(run.model_dump_json(indent=2), encoding="utf-8")
    (run_dir / "bench.csv").write_text(to_csv(run), encoding="utf-8")
    report = to_markdown(run, config.quality, previous)
    (run_dir / "report.md").write_text(report, encoding="utf-8")
    print(report)
    print(f"Bericht: {run_dir.relative_to(root) if run_dir.is_relative_to(root) else run_dir}")
    return 1 if busy or not all(r.ok for r in run.rooms) else 0


if __name__ == "__main__":
    raise SystemExit(main())
