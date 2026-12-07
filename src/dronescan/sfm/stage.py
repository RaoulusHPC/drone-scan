# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage ``sfm``: camera poses and sparse point cloud with COLMAP (KAN-36).

All flights are reconstructed together (one camera per flight). ``sfm/colmap/models/`` keeps
every partial model, ``sfm/colmap/sparse/0`` is the largest one as COLMAP text. It only exists
if enough keyframes are registered, so later stages never build on a fragment.

Why a reconstruction fails is told in numbers (KAN-99, `sfm.diagnosis`): flights without a
common area stop before the mapper (``sfm.flights_disconnected``) when the largest connected
group cannot reach the registration minimum; ``sfm.no_model`` names features per image,
matched pairs and the passages of each video that are not in the model.

Several flights (KAN-38): with sequential matching, pairs between flights (their edges against
the other flights, `sfm.merge`) are matched in addition, so flights that meet anywhere end up
in one model. A flight that still stays separate gets a hint for a bridge flight that names
the place in both videos where they come closest.

The camera model of a flight comes from its camera profile in ``scan.yaml`` (KAN-29), without
one from ``sfm.camera_model``. Intrinsics of a profile are start values that COLMAP refines.
The estimated intrinsics are stored per flight as a camera profile in ``sfm/cameras/``.
"""

from __future__ import annotations

import math
import shutil
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import structlog

from dronescan.capture.camera import CameraProfile, Intrinsics, write_camera
from dronescan.capture.scan import SCAN_FILE, FlightMeta, ScanError, load_scan
from dronescan.common import error_catalog as catalog
from dronescan.common.camera_models import CameraModel
from dronescan.common.config import Settings, SfmSettings
from dronescan.common.gpu import gpu_name
from dronescan.common.progress import progress_file
from dronescan.common.stage import (
    GPU_OOM_HINT,
    INPUT_MISSING_HINT,
    MANIFEST_NAME,
    NO_FLIGHT_HINT,
    WRITE_HINT,
    InputMissingError,
    OutOfMemoryError,
    QualityError,
    Stage,
    StageContext,
    StageError,
    load_manifest,
    require_uncleaned,
)
from dronescan.ingest.hints import format_ranges, format_time
from dronescan.ingest.stage import (
    FRAMES_DIR,
    FRAMES_TABLE,
    FlightSummary,
    IngestStage,
)
from dronescan.sfm.colmap import (
    COLMAP_IMAGE,
    Colmap,
    ColmapError,
    ColmapGpuUnavailableError,
    ColmapOutOfMemoryError,
    ColmapTimeoutError,
    ColmapUnavailableError,
    Mount,
    StepResult,
    image_id,
)
from dronescan.sfm.diagnosis import (
    Bridge,
    MatchStats,
    find_bridge,
    flight_groups,
    join_flights,
    pairs_text,
    read_match_stats,
    unregistered_passages,
)
from dronescan.sfm.merge import Pair, merge_pairs, pair_list
from dronescan.sfm.model import ModelReport, SparseModel, list_models, read_cameras, read_report
from dronescan.sfm.progress import EXTRACT, MAP, MATCH, SfmProgress

COLMAP_DIR = "colmap"
SPARSE_DIR = "sparse/0"
CAMERAS_DIR = "cameras"
_MODELS_DIR = "models"
_DATABASE = "database.db"
_IMAGE_LIST = "image_list.txt"
_MERGE_PAIRS = "merge_pairs.txt"
_VOCAB_TREE = "vocab_tree.bin"
_NO_MODEL = "failed to create any sparse model"

UNAVAILABLE_HINTS = catalog.hints("sfm.image_unavailable")
GPU_UNAVAILABLE_HINTS = catalog.hints("common.gpu_unavailable")
COLMAP_HINT = catalog.hint("sfm.colmap_failed")
QUALITY_HINTS = catalog.hints("sfm.no_model")
LOOP_WARNING = (
    "Die Erkennung bereits besuchter Orte (Loop-Detection) war nicht möglich. Das Modell kann "
    "sich über lange Wege verziehen oder in Teile zerfallen."
)
LOOP_TIMEOUT_HINT = (
    "Die Loop-Detection brauchte zu lange, meist wegen zu weniger Bildmerkmale: mit mehr Licht "
    "und Struktur neu aufnehmen. Auf langsamen Rechnern DRONESCAN_SFM__LOOP_VOCAB_TIMEOUT_S "
    "erhöhen und mit --force wiederholen."
)
LOOP_FAILED_HINT = (
    "Loop-Detection: Logdatei *_vocab_tree_builder.log in sfm/colmap/logs/ und freien "
    "Speicherplatz prüfen, dann mit --force wiederholen."
)
SPLIT_HINT = (
    "Die Aufnahme zerfällt in {count} nicht verbundene Teile: an den Übergängen erneut langsam "
    "und mit viel Überlappung aufnehmen."
)
FLIGHT_HINT = (
    "Flug {flight}: nur {registered} von {keyframes} Einzelbildern verortet. Diesen Bereich "
    "erneut aufnehmen und mit einem bereits erfassten Bereich beginnen."
)
DISCONNECTED_HINT = (
    "Flug {flights} {verb} keinen gemeinsamen Bereich mit {others}: den Türbereich "
    "zwischen den Flügen doppelt aufnehmen (der nächste Flug beginnt, wo der vorige endete) "
    "oder dort einen AprilTag anbringen, der in beiden Flügen zu sehen ist."
)
DISCONNECTED_WARNING = (
    "Flug {flights} {verb} keinen gemeinsamen Bereich mit den anderen Flügen und {fehlt} im Modell."
)
LOW_FEATURES_HINT = (
    "Im Median nur {features} Bildmerkmale je Bild (gut: ab {good}): Wände mit wenig "
    "Struktur. Näher an Möbel und Kanten fliegen, Licht einschalten und 2 bis 4 AprilTags "
    "aufhängen."
)
FEW_PAIRS_HINT = (
    "Nur {pairs} mit genug Übereinstimmungen bei {images} Einzelbildern: "
    "aufeinanderfolgende Bilder überlappen kaum. Langsamer drehen und bewegen."
)
BRIDGE_HINT = (
    "Brückenflug für Flug {flights}: Am ehesten passen Flug {main} bei {main_time} und Flug "
    "{other} bei {other_time} zusammen (vermutlich dieselbe Tür). Dort einen kurzen weiteren "
    "Flug aufnehmen: bei {main_time} aus Flug {main} beginnen und langsam durch die Tür bis zur "
    "Stelle bei {other_time} aus Flug {other} fliegen, dann zurück. Ihn als weiteren Flug "
    "hinzufügen und neu verarbeiten."
)
BRIDGE_ORDER_HINT = (
    "Brückenflug für Flug {flights}: Kein Bildpaar {verbindet} mit den übrigen Flügen. Einen "
    "kurzen weiteren Flug aufnehmen, der die Stelle bei {main_time} aus Flug {main} mit der "
    "Stelle bei {other_time} aus Flug {other} verbindet (vermutlich die Tür dazwischen), "
    "langsam hin und zurück. Ihn als weiteren Flug hinzufügen und neu verarbeiten."
)
BRIDGE_WARNING = (
    "Flug {flights} {verb} keine Verbindung zum Rest des Modells und {fehlt} {share}darin."
)
PASSAGE_HINT = (
    "Flug {flight}: nicht verortet bei {ranges} (Zeit im Video). Diese Stellen langsamer und "
    "mit mehr Überlappung erneut aufnehmen."
)

CAMERA_ASPECT_WARNING = (
    "Flug {flight}: Die Werte des Kameraprofils '{profile}' gelten für ein anderes "
    "Seitenverhältnis ({profile_size}) als die Einzelbilder ({frame_size}). COLMAP schätzt die "
    "Intrinsik deshalb selbst."
)
CAMERA_ASPECT_HINT = (
    "Ein Kameraprofil gilt nur für den Videomodus, in dem kalibriert wurde: im selben Modus "
    "aufnehmen oder für diesen Modus neu kalibrieren (`drone-scan camera calibrate`)."
)

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class _CameraSetup:
    """What COLMAP is told about a camera: model and optional start values."""

    model: CameraModel
    params: tuple[float, ...] | None = None


@dataclass
class _CameraGroup:
    """Flights with the same camera setup share one feature extraction call."""

    setup: _CameraSetup
    images: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Limits:
    """Parameters that determine the VRAM of features and matching."""

    image_edge_px: int
    num_features: int
    num_matches: int


class SfmStage(Stage):
    name: ClassVar[str] = "sfm"
    # 2: camera profiles (KAN-29); 3: diagnosis (KAN-99); 4: pairs between flights (KAN-38)
    version: ClassVar[str] = "4"
    uses_gpu: ClassVar[bool] = True
    applies_vram_limit: ClassVar[bool] = False  # COLMAP runs in its own container

    def inputs(self, scan_dir: Path) -> list[Path]:
        scan_file = scan_dir / SCAN_FILE
        if not scan_file.exists():
            return [scan_file]
        try:
            flights = load_scan(scan_dir).flights
        except ScanError as exc:
            raise InputMissingError(
                str(exc), [INPUT_MISSING_HINT], code="common.input_missing"
            ) from exc
        if not flights:
            raise InputMissingError(
                "Der Scan enthält noch kein Video.", [NO_FLIGHT_HINT], code="common.no_flight"
            )
        ingest = scan_dir / IngestStage.name
        manifest = load_manifest(ingest / MANIFEST_NAME)
        if manifest is None or manifest.status != "ok":
            raise InputMissingError(
                "Die Einzelbilder fehlen: Stufe 'ingest' ist nicht erfolgreich gelaufen.",
                [INPUT_MISSING_HINT],
                code="sfm.frames_missing",
            )
        require_uncleaned(manifest)
        # scan.yaml holds the camera profiles: a changed profile invalidates the result.
        return [scan_file] + [
            ingest / flight.id / part for flight in flights for part in (FRAMES_TABLE, FRAMES_DIR)
        ]

    def params(self, settings: Settings) -> dict[str, Any]:
        return settings.sfm.model_dump()

    def tool_versions(self) -> dict[str, str]:
        # Only the tag (= COLMAP version): a stopped docker must not invalidate a valid result.
        return {"colmap": COLMAP_IMAGE}

    def run(self, ctx: StageContext) -> None:
        work = ctx.out_dir / COLMAP_DIR
        times = _keyframes(ctx.inputs)
        images = list(times)
        groups = _camera_groups(ctx, load_scan(ctx.scan_dir).flights, images)
        ctx.metrics["gpu"] = gpu_name(ctx.settings.gpu_device)  # remaining time (KAN-93)
        ctx.metrics["colmap_image_id"] = image_id()
        if ctx.metrics["colmap_image_id"] == "missing":  # before old results are removed
            raise StageError(
                f"Das Docker-Image '{COLMAP_IMAGE}' fehlt oder Docker ist nicht erreichbar.",
                UNAVAILABLE_HINTS,
                code="sfm.image_unavailable",
            )
        try:
            for old in (work, ctx.out_dir / CAMERAS_DIR):
                if old.exists():
                    shutil.rmtree(old)
            (work / _MODELS_DIR).mkdir(parents=True)
            (work / _IMAGE_LIST).write_text("\n".join(images) + "\n", encoding="utf-8")
            for index, group in enumerate(groups):
                if len(groups) > 1:
                    text = "\n".join(group.images) + "\n"
                    (work / _group_list(index)).write_text(text, encoding="utf-8")
        except OSError as exc:
            raise StageError(
                "Ergebnisse konnten nicht geschrieben werden.",
                [WRITE_HINT],
                code="common.write_failed",
            ) from exc
        colmap = Colmap(
            mounts=[
                Mount(ctx.scan_dir / IngestStage.name, "/ingest", read_only=True),
                Mount(work, "/sfm"),
            ],
            gpu_device=ctx.settings.gpu_device,
            log_dir=work / "logs",
        )
        try:
            _Reconstruction(ctx, colmap, work, times, groups).run()
        except ColmapGpuUnavailableError as exc:
            raise StageError(
                str(exc), GPU_UNAVAILABLE_HINTS, code="common.gpu_unavailable"
            ) from exc
        except ColmapUnavailableError as exc:
            raise StageError(str(exc), UNAVAILABLE_HINTS, code="sfm.image_unavailable") from exc
        except ColmapOutOfMemoryError as exc:
            raise OutOfMemoryError(str(exc), [GPU_OOM_HINT], code="common.gpu_oom") from exc
        except ColmapError as exc:
            raise StageError(str(exc), [COLMAP_HINT], code="sfm.colmap_failed") from exc
        finally:
            ctx.record_peak_vram(colmap.peak_vram_mib)


class _Reconstruction:
    """One run of the COLMAP steps; collects metrics in the stage context."""

    def __init__(
        self,
        ctx: StageContext,
        colmap: Colmap,
        work: Path,
        times: dict[str, float],
        groups: list[_CameraGroup],
    ) -> None:
        self._ctx = ctx
        self._cfg: SfmSettings = ctx.settings.sfm
        self._colmap = colmap
        self._work = work
        self._times = times  # keyframe → video time (s), in temporal order per flight
        self._images = list(times)
        self._groups = groups
        self._stats: MatchStats | None = None
        self._disconnected: set[str] = set()  # named before the mapper
        self._bridged: set[str] = set()  # in a separate model after the mapper
        self._exhaustive = len(times) <= self._cfg.exhaustive_max_keyframes
        self._merge = [] if self._exhaustive else _merge_pairs(self._cfg, self._images)
        self._seconds: dict[str, float] = {}
        self._progress = SfmProgress(progress_file(ctx.out_dir), len(times))

    def run(self) -> None:
        self._ctx.metrics["keyframes"] = len(self._images)
        self._ctx.metrics["matcher"] = "exhaustive" if self._exhaustive else "sequential+loop"
        self._ctx.metrics["merge_pairs"] = len(self._merge)
        self._ctx.metrics["seconds"] = self._seconds
        self._ctx.metrics["oom_retry"] = False
        self._features_and_matches()
        self._diagnose_matches()
        self._map()
        models = list_models(self._work / _MODELS_DIR)
        self._ctx.metrics["model_sizes"] = [model.images for model in models]
        if not models:
            self._ctx.metrics.update(registered_images=0, registration_ratio=0.0)
            keyframes = Counter(_flight(image) for image in self._images)
            per_flight = ", ".join(f"{f}: 0 von {n}" for f, n in keyframes.items())
            raise QualityError(
                f"Aus den {len(self._images)} Einzelbildern entstand kein 3D-Modell"
                f"{self._match_summary()}. Kein Flug ist verortet ({per_flight}).",
                self._cause_hints() + QUALITY_HINTS,
                code="sfm.no_model",
            )
        self._evaluate(models)

    def _diagnose_matches(self) -> None:
        """Counts from the database; stops early if the flights cannot form one model."""
        cfg = self._cfg
        self._stats = read_match_stats(self._work / _DATABASE, cfg.min_link_matches)
        if self._stats is None:
            return
        self._ctx.metrics["features_median"] = self._stats.features_median
        self._ctx.metrics["matched_pairs"] = self._stats.matched_pairs
        keyframes = Counter(_flight(image) for image in self._images)
        if len(keyframes) < 2:
            return
        groups = flight_groups(keyframes, self._stats.flight_links, cfg.min_link_pairs)
        self._ctx.metrics["flight_groups"] = groups
        if len(groups) == 1:
            return
        main = groups[0]
        hints = []
        for group in groups[1:]:
            hints.append(_disconnected(DISCONNECTED_HINT, group, main))
            hints += self._bridge(main, group)
        share = sum(keyframes[flight] for flight in main) / len(self._images)
        if share < cfg.min_registration_ratio:
            parts = "; ".join(join_flights(group) for group in groups)
            raise QualityError(
                f"Die Flüge zerfallen in {len(groups)} Gruppen ohne gemeinsamen Bereich "
                f"({parts}). Höchstens {_percent(share)} der Einzelbilder können in ein "
                f"gemeinsames Modell (mindestens {_percent(cfg.min_registration_ratio)} nötig).",
                hints,
                code="sfm.flights_disconnected",
            )
        for group in groups[1:]:
            self._disconnected.update(group)
            self._ctx.warn(_disconnected(DISCONNECTED_WARNING, group, main))
        for hint in hints:
            self._ctx.hint(hint)

    def _match_summary(self) -> str:
        stats = self._stats
        if stats is None or stats.features_median is None:
            return ""
        return (
            f" (im Median {stats.features_median:.0f} Bildmerkmale je Bild, "
            f"{pairs_text(stats.matched_pairs)} mit genug Übereinstimmungen)"
        )

    def _cause_hints(self) -> list[str]:
        """Hints for the measured cause: too few features (texture), too little overlap."""
        stats, cfg = self._stats, self._cfg
        if stats is None:
            return []
        hints = []
        if stats.features_median is not None and stats.features_median < cfg.low_features_per_image:
            hints.append(
                LOW_FEATURES_HINT.format(
                    features=f"{stats.features_median:.0f}", good=cfg.low_features_per_image
                )
            )
        if stats.matched_pairs < len(self._images) - 1:  # fewer than a connected chain needs
            hints.append(
                FEW_PAIRS_HINT.format(
                    pairs=pairs_text(stats.matched_pairs), images=len(self._images)
                )
            )
        return hints

    def _record(self, step: str, result: StepResult) -> None:
        self._seconds[step] = round(self._seconds.get(step, 0.0) + result.seconds, 1)

    def _features_and_matches(self) -> None:
        cfg = self._cfg
        limits = _Limits(cfg.max_image_edge_px, cfg.max_num_features, cfg.max_num_matches)
        self._ctx.metrics["limits"] = asdict(limits)
        try:
            self._extract(limits)
            self._match(limits)
        except ColmapOutOfMemoryError:
            edge = min(cfg.oom_retry_image_edge_px, cfg.max_image_edge_px)
            count = min(cfg.oom_retry_num_features, cfg.max_num_features)
            matches = min(cfg.oom_retry_num_matches, cfg.max_num_matches)
            log.warning("sfm_oom_retry", image_edge_px=edge, num_features=count)
            self._ctx.metrics["oom_retry"] = True
            self._ctx.warn(
                "Der Grafikspeicher reichte nicht, zweiter Versuch mit kleineren Werten "
                f"({edge} px, {count} Merkmale je Bild). Für die volle Qualität andere "
                "GPU-Programme schließen und mit --force wiederholen."
            )
            for leftover in self._work.glob(f"{_DATABASE}*"):
                leftover.unlink()
            reduced = _Limits(edge, count, matches)
            self._ctx.metrics["limits"] = asdict(reduced)
            self._extract(reduced)
            self._match(reduced)

    def _extract(self, limits: _Limits) -> None:
        """One call per camera setup (the ImageReader options apply to all listed images)."""
        self._progress.start(EXTRACT)
        offset = 0
        for index, group in enumerate(self._groups):
            image_list = _IMAGE_LIST if len(self._groups) == 1 else _group_list(index)
            options: dict[str, str | int | float] = {
                "database_path": f"/sfm/{_DATABASE}",
                "image_path": "/ingest",
                "image_list_path": f"/sfm/{image_list}",
                "ImageReader.camera_model": group.setup.model,
                "ImageReader.single_camera_per_folder": 1,  # one folder per flight
                "FeatureExtraction.use_gpu": 1,
                "FeatureExtraction.gpu_index": 0,  # the container sees a single GPU
                "FeatureExtraction.max_image_size": limits.image_edge_px,
                "SiftExtraction.max_num_features": limits.num_features,
            }
            if group.setup.params is not None:
                options["ImageReader.camera_params"] = ",".join(
                    f"{value:.17g}" for value in group.setup.params
                )
            on_line = self._progress.extractor(offset)
            result = self._colmap.run("feature_extractor", options, gpu=True, on_line=on_line)
            self._record("features", result)
            offset += len(group.images)

    def _match(self, limits: _Limits) -> None:
        options: dict[str, str | int | float] = {
            "database_path": f"/sfm/{_DATABASE}",
            "FeatureMatching.use_gpu": 1,
            "FeatureMatching.gpu_index": 0,
            "FeatureMatching.max_num_matches": limits.num_matches,
        }
        self._progress.start(MATCH)
        if self._exhaustive:
            on_line = self._progress.matcher()
            result = self._colmap.run("exhaustive_matcher", options, gpu=True, on_line=on_line)
            self._record("matching", result)
            return
        options["SequentialMatching.overlap"] = self._cfg.sequential_overlap
        if self._build_vocab_tree():
            options["SequentialMatching.loop_detection"] = 1
            options["SequentialMatching.vocab_tree_path"] = f"/sfm/{_VOCAB_TREE}"
        # Both matchers share the phase in proportion to their pairs (an estimate: the pairs of
        # the loop detection are not counted).
        sequential = len(self._images) * self._cfg.sequential_overlap
        split = sequential / (sequential + len(self._merge))
        on_line = self._progress.matcher((0.0, split) if self._merge else None)
        result = self._colmap.run("sequential_matcher", options, gpu=True, on_line=on_line)
        (self._work / _VOCAB_TREE).unlink(missing_ok=True)
        self._record("matching", result)
        if self._merge:
            self._match_between_flights(limits, split)

    def _match_between_flights(self, limits: _Limits, start: float) -> None:
        """Pairs between flights that sequential matching never compares (KAN-38)."""
        try:
            (self._work / _MERGE_PAIRS).write_text(pair_list(self._merge), encoding="utf-8")
        except OSError as exc:
            raise StageError(
                "Ergebnisse konnten nicht geschrieben werden.",
                [WRITE_HINT],
                code="common.write_failed",
            ) from exc
        options: dict[str, str | int | float] = {
            "database_path": f"/sfm/{_DATABASE}",
            "match_list_path": f"/sfm/{_MERGE_PAIRS}",
            "match_type": "pairs",
            "FeatureMatching.use_gpu": 1,
            "FeatureMatching.gpu_index": 0,
            "FeatureMatching.max_num_matches": limits.num_matches,
        }
        on_line = self._progress.matcher((start, 1.0))
        result = self._colmap.run("matches_importer", options, gpu=True, on_line=on_line)
        self._record("merge_matching", result)

    def _build_vocab_tree(self) -> bool:
        """Vocabulary tree from the scan's own features: no download, no foreign weights."""
        options: dict[str, str | int | float] = {
            "database_path": f"/sfm/{_DATABASE}",
            "vocab_tree_path": f"/sfm/{_VOCAB_TREE}",
            "num_visual_words": self._cfg.loop_vocab_words,
            "num_iterations": self._cfg.loop_vocab_iterations,
            "num_rounds": self._cfg.loop_vocab_rounds,
            "max_num_descriptors": self._cfg.loop_vocab_max_descriptors,
        }
        try:
            result = self._colmap.run(
                "vocab_tree_builder", options, timeout_s=self._cfg.loop_vocab_timeout_s
            )
            self._record("vocab_tree", result)
        except ColmapUnavailableError:
            raise
        except ColmapError as exc:
            # Without features COLMAP 4.2.1 hangs. The scan stays usable, but drift is not
            # corrected and the registration thresholds cannot detect it: always warn.
            self._ctx.metrics["matcher"] = "sequential"
            if LOOP_WARNING not in self._ctx.warnings:
                self._ctx.warn(LOOP_WARNING)
                timeout = isinstance(exc, ColmapTimeoutError)
                self._ctx.hint(LOOP_TIMEOUT_HINT if timeout else LOOP_FAILED_HINT)
            return False
        self._ctx.metrics["matcher"] = "sequential+loop"
        if LOOP_WARNING in self._ctx.warnings:  # second attempt after an OOM was successful
            self._ctx.warnings.remove(LOOP_WARNING)
            loop_hints = (LOOP_TIMEOUT_HINT, LOOP_FAILED_HINT)
            self._ctx.hints[:] = [hint for hint in self._ctx.hints if hint not in loop_hints]
        return True

    def _map(self) -> None:
        options: dict[str, str | int | float] = {
            "database_path": f"/sfm/{_DATABASE}",
            "image_path": "/ingest",
            "output_path": f"/sfm/{_MODELS_DIR}",
            "Mapper.ba_use_gpu": 0,
        }
        self._progress.start(MAP)
        try:
            self._record(
                "mapper", self._colmap.run("mapper", options, on_line=self._progress.mapper())
            )
        except ColmapUnavailableError:
            raise
        except ColmapError as exc:
            if _NO_MODEL not in exc.output.lower():
                raise  # a model that could not be built is a quality problem, not an error

    def _evaluate(self, models: list[SparseModel]) -> None:
        best = models[0]
        text_dir = self._work / "best"
        text_dir.mkdir()
        options: dict[str, str | int | float] = {
            "input_path": f"/sfm/{_MODELS_DIR}/{best.path.name}",
            "output_path": f"/sfm/{text_dir.name}",
            "output_type": "TXT",
        }
        self._colmap.run("model_converter", options)
        report = read_report(text_dir)
        total, registered = len(self._images), len(report.image_names)
        ratio = registered / total
        flights = self._per_flight(report)
        bridge_hints = self._separate_flights(models, report)
        self._ctx.metrics.update(
            registered_images=registered,
            registration_ratio=math.floor(ratio * 10000 + 1e-9) / 10000,
            mean_reprojection_error_px=round(report.mean_reprojection_error_px, 4),
            points=report.points,
            flights=flights,
        )
        log.info("sfm_registered", registered=registered, keyframes=total, models=len(models))
        if ratio < self._cfg.target_registration_ratio:
            message = (
                f"Nur {registered} von {total} Einzelbildern ({_percent(ratio)}) konnten im "
                "größten Teilmodell verortet werden"
            )
            hints = bridge_hints + self._hints(len(models), flights, report.image_names)
            if ratio < self._cfg.min_registration_ratio:
                shutil.rmtree(text_dir)
                needed = _percent(self._cfg.min_registration_ratio)
                raise QualityError(
                    f"{message} (mindestens {needed} nötig).", hints, code="sfm.no_model"
                )
            goal = _percent(self._cfg.target_registration_ratio)
            self._ctx.warn(f"{message} (Ziel: {goal}). Teile des Modells können fehlen.")
            for hint in hints:
                self._ctx.hint(hint)
        else:  # a small flight may be missing although the ratio is reached
            for hint in bridge_hints:
                self._ctx.hint(hint)
        sparse = self._work / SPARSE_DIR
        sparse.parent.mkdir()
        text_dir.rename(sparse)
        self._store_cameras(report, sparse)

    def _bridge(self, main: list[str], group: list[str]) -> list[str]:
        """Hint for a bridge flight from the flights ``main`` to the separate ``group``."""
        main_images = [image for image in self._images if _flight(image) in main]
        return self._bridge_between(main_images, group)

    def _bridge_between(self, main_images: list[str], group: list[str]) -> list[str]:
        """The hint as a list: empty if no keyframe of another flight is on the main side."""
        other = [image for image in self._images if _flight(image) in group]
        cross = self._stats.cross_matches if self._stats is not None else {}
        bridge = find_bridge(cross, self._times, main_images, other)
        if bridge is None:
            return []
        self._ctx.metrics.setdefault("bridges", []).append(
            {
                "flights": [bridge.main[0], bridge.other[0]],
                "times_s": [bridge.main[1], bridge.other[1]],
                "matches": bridge.matches,
            }
        )
        return [_bridge_hint(bridge, group)]

    def _separate_flights(self, models: list[SparseModel], report: ModelReport) -> list[str]:
        """Flights that mostly ended up in another partial model than the largest one.

        Each of them gets a warning and a bridge hint; the other models are read as text for
        their image names only (small models with fewer than ``min_gap_keyframes`` images are
        skipped: they cannot hold a flight worth naming).
        """
        keyframes = Counter(_flight(image) for image in self._images)
        if len(keyframes) < 2 or len(models) < 2:
            return []
        main = Counter(_flight(image) for image in report.image_names)
        parts = [main]
        for model in models[1:]:
            if model.images >= self._cfg.min_gap_keyframes:
                parts.append(Counter(_flight(image) for image in self._model_images(model)))
        self._ctx.metrics["model_flights"] = [dict(sorted(part.items())) for part in parts]
        owners: dict[int, list[str]] = {}
        for flight in keyframes:
            if flight in self._disconnected:
                continue  # already named before the mapper
            index = max(range(len(parts)), key=lambda i: (parts[i][flight], -i))
            if index > 0 and parts[index][flight] > 0:
                owners.setdefault(index, []).append(flight)
        hints: list[str] = []
        for group in owners.values():
            self._bridged.update(group)
            share = "größtenteils " if any(main[flight] for flight in group) else ""
            self._ctx.warn(BRIDGE_WARNING.format(share=share, **_flight_words(group)))
            hints += self._bridge_between(report.image_names, group)
        return hints

    def _model_images(self, model: SparseModel) -> list[str]:
        text_dir = self._work / f"part_{model.path.name}"
        text_dir.mkdir()
        options: dict[str, str | int | float] = {
            "input_path": f"/sfm/{_MODELS_DIR}/{model.path.name}",
            "output_path": f"/sfm/{text_dir.name}",
            "output_type": "TXT",
        }
        self._colmap.run("model_converter", options)
        names = read_report(text_dir).image_names
        shutil.rmtree(text_dir)
        return names

    def _store_cameras(self, report: ModelReport, sparse: Path) -> None:
        """Estimated intrinsics per flight as camera profiles (reusable with --camera)."""
        cameras = read_cameras(sparse)
        flight_cameras: dict[str, int] = {}
        for image, camera_id in report.image_cameras.items():
            flight_cameras.setdefault(_flight(image), camera_id)
        metrics = self._ctx.metrics["cameras"]
        for flight, camera_id in sorted(flight_cameras.items()):
            camera = cameras[camera_id]
            intrinsics = Intrinsics(width=camera.width, height=camera.height, params=camera.params)
            profile = CameraProfile.model_validate(
                {
                    "name": flight,
                    "description": f"Von COLMAP geschätzt (Flug {flight}).",
                    "model": camera.model,  # one of the models passed to COLMAP
                    "intrinsics": intrinsics,
                    "source": "colmap",
                }
            )
            try:
                write_camera(profile, self._ctx.out_dir / CAMERAS_DIR / f"{flight}.yaml")
            except OSError as exc:
                raise StageError(
                    "Ergebnisse konnten nicht geschrieben werden.",
                    [WRITE_HINT],
                    code="common.write_failed",
                ) from exc
            metrics[flight]["estimated"] = intrinsics.model_dump()

    def _per_flight(self, report: ModelReport) -> dict[str, dict[str, int]]:
        flights: dict[str, dict[str, int]] = {}
        for image in self._images:
            entry = flights.setdefault(_flight(image), {"keyframes": 0, "registered": 0})
            entry["keyframes"] += 1
        for image in report.image_names:
            flights[_flight(image)]["registered"] += 1
        return flights

    def _hints(
        self, models: int, flights: dict[str, dict[str, int]], registered: list[str]
    ) -> list[str]:
        cfg = self._cfg
        hints = self._cause_hints() + list(QUALITY_HINTS)
        if models > 1:
            hints.append(SPLIT_HINT.format(count=models))
        if len(flights) > 1:
            hints += [
                FLIGHT_HINT.format(flight=flight, **counts)
                for flight, counts in flights.items()
                if counts["registered"] < cfg.min_registration_ratio * counts["keyframes"]
                and flight not in self._disconnected | self._bridged  # named by their own hints
            ]
        passages = unregistered_passages(self._times, registered, cfg.min_gap_keyframes)
        self._ctx.metrics["unregistered_passages"] = {
            flight: [list(passage) for passage in ranges] for flight, ranges in passages.items()
        }
        hints += [
            PASSAGE_HINT.format(
                flight=flight, ranges=format_ranges(ranges, cfg.max_listed_passages)
            )
            for flight, ranges in passages.items()
            # a flight missing as a whole is named by FLIGHT_HINT or its disconnection hint
            if flight not in self._disconnected | self._bridged
            and flights[flight]["registered"] > 0
        ]
        return hints


def _flight_words(group: list[str]) -> dict[str, str]:
    many = len(group) > 1
    return {
        "flights": join_flights(group),
        "verb": "haben" if many else "hat",
        "fehlt": "fehlen" if many else "fehlt",
        "verbindet": "verbindet sie" if many else "verbindet ihn",
    }


def _disconnected(template: str, group: list[str], main: list[str]) -> str:
    others = f"{'den Flügen' if len(main) > 1 else 'Flug'} {join_flights(main)}"
    return template.format(others=others, **_flight_words(group))


def _bridge_hint(bridge: Bridge, group: list[str]) -> str:
    (main, main_time), (other, other_time) = bridge.main, bridge.other
    template = BRIDGE_HINT if bridge.matches else BRIDGE_ORDER_HINT
    return template.format(
        main=main,
        main_time=format_time(main_time),
        other=other,
        other_time=format_time(other_time),
        **_flight_words(group),
    )


def _merge_pairs(cfg: SfmSettings, images: list[str]) -> list[Pair]:
    flights: dict[str, list[str]] = {}
    for image in images:
        flights.setdefault(_flight(image), []).append(image)
    return merge_pairs(flights, cfg.merge_edge_keyframes, cfg.merge_stride, cfg.merge_max_pairs)


def _group_list(index: int) -> str:
    return f"image_list_{index}.txt"


def _frame_size(scan_dir: Path, flight: str) -> tuple[int, int]:
    path = scan_dir / IngestStage.name / flight / MANIFEST_NAME
    try:
        summary = FlightSummary.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InputMissingError(
            f"Flug {flight}: Angaben zu den Einzelbildern fehlen.",
            [INPUT_MISSING_HINT],
            code="sfm.frames_missing",
        ) from exc
    return summary.frame_width, summary.frame_height


def _camera_setup(ctx: StageContext, flight: FlightMeta) -> _CameraSetup:
    profile = flight.camera
    if profile is None:
        return _CameraSetup(ctx.settings.sfm.camera_model)
    if profile.intrinsics is None:
        return _CameraSetup(profile.model)
    width, height = _frame_size(ctx.scan_dir, flight.id)
    params = profile.params_for(width, height)
    if params is None:
        ctx.warn(
            CAMERA_ASPECT_WARNING.format(
                flight=flight.id,
                profile=profile.name,
                profile_size=f"{profile.intrinsics.width}x{profile.intrinsics.height}",
                frame_size=f"{width}x{height}",
            )
        )
        if CAMERA_ASPECT_HINT not in ctx.hints:
            ctx.hint(CAMERA_ASPECT_HINT)
        return _CameraSetup(profile.model)
    return _CameraSetup(profile.model, tuple(params))


def _camera_groups(
    ctx: StageContext, flights: list[FlightMeta], images: list[str]
) -> list[_CameraGroup]:
    """Group the keyframes by camera setup, in the order of the flights."""
    setups = {flight.id: _camera_setup(ctx, flight) for flight in flights}
    ctx.metrics["cameras"] = {
        flight.id: {
            "profile": flight.camera.name if flight.camera else None,
            "model": setups[flight.id].model,
            "start_params": list(setups[flight.id].params or []) or None,
        }
        for flight in flights
    }
    groups: dict[_CameraSetup, _CameraGroup] = {}
    for image in images:
        setup = setups[_flight(image)]
        groups.setdefault(setup, _CameraGroup(setup)).images.append(image)
    return list(groups.values())


def _flight(image: str) -> str:
    return image.split("/", 1)[0]


def _percent(ratio: float) -> str:
    """Rounded down, so a value below a threshold never reads like the threshold."""
    value = math.floor(ratio * 1000 + 1e-9) / 10
    return f"{value:g} %".replace(".", ",")


def _keyframes(inputs: list[Path]) -> dict[str, float]:
    """Image names relative to ``ingest/`` → video time (s), in temporal order per flight."""
    import pyarrow.parquet as pq

    images: dict[str, float] = {}
    for table_path in (path for path in inputs if path.name == FRAMES_TABLE):
        flight_dir = table_path.parent
        rows = pq.read_table(table_path, columns=["timestamp_s", "file"]).to_pylist()
        rows = [row for row in rows if row["file"] is not None]
        for row in sorted(rows, key=lambda row: row["timestamp_s"]):
            if not (flight_dir / row["file"]).is_file():
                raise InputMissingError(
                    f"Flug {flight_dir.name}: Einzelbilder fehlen.",
                    [INPUT_MISSING_HINT],
                    code="sfm.frames_missing",
                )
            images[f"{flight_dir.name}/{row['file']}"] = row["timestamp_s"]
    return images
