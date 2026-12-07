# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage framework: every pipeline stage follows the same contract (architecture §5.2).

``drone-scan <stage> --scan <dir> [--profile] [--force]`` reads defined inputs,
writes ``<scan>/<stage>/`` plus ``manifest.json`` and exits with
0 ok · 10 input missing · 20 quality insufficient · 30 OOM · 1 other error.
A stage is skipped when its manifest is valid: status ok and the same stage
version, input hashes, parameters and tool versions, and its intermediate results were not
removed by a cleanup (``cleaned``, KAN-64).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import tempfile
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import structlog
import typer
from pydantic import BaseModel, ConfigDict, ValidationError

from dronescan import __version__
from dronescan.common import error_catalog as catalog
from dronescan.common import gpu
from dronescan.common.config import ProfileError, Settings, describe_validation_error, load_settings
from dronescan.common.gpu_lock import GpuBusyError, GpuLockError, stage_gpu_lock
from dronescan.common.progress import mark_started

MANIFEST_NAME = "manifest.json"
_HASH_CHUNK = 1024 * 1024
_MANIFEST_MODE = 0o644  # readable by server/worker containers running as another uid

log = structlog.get_logger(__name__)

Status = Literal["ok", "input_missing", "quality_insufficient", "oom", "error"]


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    INPUT_MISSING = 10
    QUALITY_INSUFFICIENT = 20
    OOM = 30


_STATUS: dict[ExitCode, Status] = {
    ExitCode.OK: "ok",
    ExitCode.ERROR: "error",
    ExitCode.INPUT_MISSING: "input_missing",
    ExitCode.QUALITY_INSUFFICIENT: "quality_insufficient",
    ExitCode.OOM: "oom",
}

GPU_OOM_HINT = catalog.hint("common.gpu_oom")
RAM_OOM_HINT = catalog.hint("common.ram_oom")
ERROR_HINT = catalog.hint("common.unexpected")
INTERRUPTED = catalog.cause("common.interrupted")
INTERRUPTED_HINT = catalog.hint("common.interrupted")
INPUT_MISSING_HINT = catalog.hint("common.input_missing")
NO_FLIGHT_HINT = catalog.hint("common.no_flight")
WRITE_HINT = catalog.hint("common.write_failed")


class StageError(Exception):
    """Expected stage failure with a user-facing (German) message and hints."""

    exit_code: ClassVar[ExitCode] = ExitCode.ERROR
    default_code: ClassVar[str] = "common.unexpected"

    def __init__(
        self, message: str, hints: list[str] | None = None, *, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.hints = list(hints or [])
        # Code from error_catalog.yaml; every raise site names its own (checked by a test).
        self.code = code or self.default_code


class InputMissingError(StageError):
    exit_code: ClassVar[ExitCode] = ExitCode.INPUT_MISSING
    default_code: ClassVar[str] = "common.input_missing"


class QualityError(StageError):
    """Input quality is insufficient; always carries concrete hints (exit 20)."""

    exit_code: ClassVar[ExitCode] = ExitCode.QUALITY_INSUFFICIENT
    default_code: ClassVar[str] = "ingest.quality_red"

    def __init__(self, message: str, hints: list[str], *, code: str | None = None) -> None:
        if not hints:
            raise ValueError("QualityError needs at least one hint for the user")
        super().__init__(message, hints, code=code)


class OutOfMemoryError(StageError):
    """An external GPU tool ran out of VRAM (exit 30)."""

    exit_code: ClassVar[ExitCode] = ExitCode.OOM
    default_code: ClassVar[str] = "common.gpu_oom"


class Manifest(BaseModel):
    """Content of ``<scan>/<stage>/manifest.json``."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    version: str
    profile: str
    inputs: dict[str, str]
    params: dict[str, Any]
    tools: dict[str, str]
    started: datetime
    finished: datetime
    peak_vram_mb: float | None
    status: Status
    exit_code: int
    error: str | None = None
    error_code: str | None = None  # id from error_catalog.yaml when status is not ok
    warnings: list[str] = []
    hints: list[str] = []
    metrics: dict[str, Any] = {}  # measured results of the stage (no image content)
    # Set when a cleanup (KAN-64) removed intermediate results of this stage: the manifest
    # still describes the result (status, metrics), but it is never a cache hit again.
    cleaned: datetime | None = None


@dataclass
class StageContext:
    """What a stage may use while running; collects warnings and hints."""

    scan_dir: Path
    out_dir: Path
    settings: Settings
    inputs: list[Path]
    warnings: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    peak_vram_mb: float | None = None  # only set by GPU stages without PyTorch
    # The user accepted a red quality ampel for this run (``--accept-quality``, KAN-99). Not
    # part of the cache key: an accepted result stays valid for later runs of the same input.
    accept_quality: bool = False

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def hint(self, message: str) -> None:
        self.hints.append(message)

    def record_peak_vram(self, mib: float | None) -> None:
        """Keep the highest peak of the external GPU processes of this stage."""
        if mib is not None:
            self.peak_vram_mb = max(mib, self.peak_vram_mb or 0.0)


class Stage(ABC):
    """Base class for pipeline stages. Subclasses set ``name`` and ``version``.

    Constructors must be cheap (no heavy imports); work belongs in `run`.
    """

    name: ClassVar[str]
    version: ClassVar[str]
    uses_gpu: ClassVar[bool] = False
    """The stage needs the GPU: it takes the GPU lock of its card (KAN-80, KAN-92) while it
    runs."""
    applies_vram_limit: ClassVar[bool] = True
    """Only with ``uses_gpu``: apply the PyTorch allocator limit and measure the peak in this
    process. False for stages that use the GPU through a subprocess or container (COLMAP): they
    take the lock but the runner makes no torch calls; they report their own peak with
    `StageContext.record_peak_vram`."""
    quality_override: ClassVar[bool] = False
    """The stage offers ``--accept-quality``: a red quality ampel only warns (KAN-99)."""

    @abstractmethod
    def inputs(self, scan_dir: Path) -> list[Path]:
        """Input files/directories read by this stage; must lie inside ``scan_dir``."""

    def params(self, settings: Settings) -> dict[str, Any]:
        """Parameters that influence the output (part of the cache key, JSON-serialisable)."""
        return {}

    def tool_versions(self) -> dict[str, str]:
        """Versions of external tools (COLMAP, gsplat, ...); a change invalidates the cache."""
        return {}

    @abstractmethod
    def run(self, ctx: StageContext) -> None:
        """Produce all outputs in ``ctx.out_dir``; raise StageError subclasses on failure.

        The framework does not clear ``out_dir`` (stages may keep per-flight
        subfolders), so a stage must overwrite or remove its own old outputs.
        """


@dataclass(frozen=True)
class StageResult:
    exit_code: ExitCode
    skipped: bool
    manifest: Manifest


def hash_path(path: Path) -> str:
    """SHA-256 of a file, or of a directory tree (relative paths + file contents)."""
    digest = hashlib.sha256()
    if path.is_dir():
        for child in sorted(p for p in path.rglob("*") if p.is_file()):
            digest.update(child.relative_to(path).as_posix().encode())
            digest.update(b"\0")
            digest.update(hash_path(child).encode())
        return digest.hexdigest()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def is_oom(exc: BaseException) -> bool:
    """True for GPU/host out-of-memory errors (torch, CUDA extensions, MemoryError)."""
    if isinstance(exc, MemoryError) or type(exc).__name__ == "OutOfMemoryError":
        return True
    return isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower()


def _jsonable(params: dict[str, Any]) -> dict[str, Any]:
    """Normalise params the way they look after a manifest round trip (tuples → lists, ...)."""
    data: dict[str, Any] = json.loads(json.dumps(params, default=str, sort_keys=True))
    return data


def _tools(stage: Stage) -> dict[str, str]:
    return {"python": platform.python_version(), "drone-scan": __version__, **stage.tool_versions()}


def _redact(text: str, scan_dir: Path) -> str:
    """Remove absolute paths that may contain personal names (CLAUDE.md)."""
    for prefix in {str(scan_dir.resolve()), str(scan_dir), str(Path.home())}:
        if prefix and prefix != ".":
            text = text.replace(prefix, "<scan>" if prefix != str(Path.home()) else "~")
    return text


def load_manifest(path: Path) -> Manifest | None:
    try:
        return Manifest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError):
        return None


def _write_manifest(manifest: Manifest, path: Path) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(manifest.model_dump_json(indent=2))
        os.chmod(tmp, _MANIFEST_MODE)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def mark_cleaned(path: Path, when: datetime) -> bool:
    """Record a cleanup (KAN-64) in the manifest at ``path`` (atomic). False if there is no
    readable manifest or it is marked already."""
    manifest = load_manifest(path)
    if manifest is None or manifest.cleaned is not None:
        return False
    _write_manifest(manifest.model_copy(update={"cleaned": when}), path)
    return True


def require_uncleaned(manifest: Manifest) -> None:
    """Raise exit 10 if a cleanup removed the intermediate results of an input stage: a
    following stage cannot run alone, the whole pipeline has to run again (KAN-64)."""
    if manifest.cleaned is not None:
        raise InputMissingError(
            f"Die Zwischenstände der Stufe '{manifest.stage}' wurden beim Aufräumen gelöscht.",
            catalog.hints("common.input_cleaned"),
            code="common.input_cleaned",
        )


class _OutsideScanError(Exception):
    pass


@dataclass
class _Run:
    """Mutable state of one stage run, turned into the manifest at the end."""

    stage: Stage
    scan_dir: Path
    settings: Settings
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    inputs: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    peak: float | None = None
    error: str | None = None
    error_code: str | None = None
    warnings: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    lock_wait_s: float | None = None  # time spent waiting for the GPU lock (part of started..)

    @property
    def out_dir(self) -> Path:
        return self.scan_dir / self.stage.name

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.scan_dir.resolve()).as_posix()
        except ValueError as exc:
            raise _OutsideScanError(path.name) from exc

    def manifest(self, code: ExitCode) -> Manifest:
        return Manifest(
            stage=self.stage.name,
            version=self.stage.version,
            profile=self.settings.profile,
            inputs=self.inputs,
            params=self.params,
            tools=_tools(self.stage),
            started=self.started,
            finished=datetime.now(UTC),
            peak_vram_mb=self.peak,
            status=_STATUS[code],
            exit_code=int(code),
            error=None if self.error is None else _redact(self.error, self.scan_dir),
            error_code=self.error_code,
            warnings=self.warnings,
            hints=self.hints,
            # the wait is in started..finished: `make bench` subtracts it (KAN-27)
            metrics=self.metrics
            if self.lock_wait_s is None
            else {**self.metrics, "gpu_lock_wait_s": self.lock_wait_s},
        )

    def finish(self, code: ExitCode) -> StageResult:
        manifest = self.manifest(code)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        _write_manifest(manifest, self.out_dir / MANIFEST_NAME)
        event = "stage_finished" if code is ExitCode.OK else "stage_failed"
        log.info(event, stage=self.stage.name, exit_code=int(code), peak_vram_mb=self.peak)
        return StageResult(exit_code=code, skipped=False, manifest=manifest)


def _is_cache_hit(previous: Manifest | None, run: _Run) -> bool:
    return (
        previous is not None
        and previous.status == "ok"
        and previous.cleaned is None
        and previous.version == run.stage.version
        and previous.inputs == run.inputs
        and previous.params == run.params
        and previous.tools == _tools(run.stage)
    )


def run_stage(
    stage: Stage,
    scan_dir: Path,
    settings: Settings,
    force: bool = False,
    accept_quality: bool = False,
) -> StageResult:
    """Run ``stage`` for ``scan_dir`` following the stage contract."""
    run = _Run(stage=stage, scan_dir=scan_dir, settings=settings)
    if not scan_dir.is_dir():
        # Never create directories for a mistyped --scan path.
        run.error = f"Scan-Verzeichnis '{scan_dir.name}' existiert nicht."
        run.error_code = "common.scan_dir_missing"
        run.hints.extend(catalog.hints(run.error_code))
        log.info("stage_failed", stage=stage.name, exit_code=int(ExitCode.INPUT_MISSING))
        return StageResult(
            ExitCode.INPUT_MISSING, skipped=False, manifest=run.manifest(ExitCode.INPUT_MISSING)
        )

    # Holds the GPU lock until the manifest is written; closed on every exit path.
    with ExitStack() as exit_stack:
        return _run_locked(stage, scan_dir, settings, force, accept_quality, run, exit_stack)


def _run_locked(
    stage: Stage,
    scan_dir: Path,
    settings: Settings,
    force: bool,
    accept_quality: bool,
    run: _Run,
    exit_stack: ExitStack,
) -> StageResult:
    gpu_started = False
    acquiring = False
    code = ExitCode.OK
    ctx: StageContext | None = None
    try:
        input_paths = stage.inputs(scan_dir)
        run.params = _jsonable(stage.params(settings))
        _hash_inputs(run, input_paths)

        manifest_path = run.out_dir / MANIFEST_NAME
        if not force and _is_cache_hit(load_manifest(manifest_path), run):
            log.info("stage_skipped", stage=stage.name)
            cached = load_manifest(manifest_path)
            assert cached is not None
            return StageResult(exit_code=ExitCode.OK, skipped=True, manifest=cached)

        if stage.uses_gpu:
            # Only a stage that really runs takes the lock (not cached ones). Held until the
            # manifest is written, so the next GPU stage starts after this one fully finished.
            acquiring = True
            asked = time.monotonic()
            waited = exit_stack.enter_context(stage_gpu_lock(settings))
            acquiring = False
            if waited:
                run.lock_wait_s = round(time.monotonic() - asked, 1)
                mark_started(run.out_dir)  # the remaining time counts from here (KAN-93)
                # Another job ran meanwhile: it may have produced exactly this result or
                # changed the inputs, so look again before computing.
                _hash_inputs(run, input_paths)
                if not force and _is_cache_hit(load_manifest(manifest_path), run):
                    log.info("stage_skipped", stage=stage.name, after_wait=True)
                    cached = load_manifest(manifest_path)
                    assert cached is not None
                    return StageResult(exit_code=ExitCode.OK, skipped=True, manifest=cached)
        run.out_dir.mkdir(parents=True, exist_ok=True)
        manifest_path.unlink(missing_ok=True)  # a crash must not leave a valid cache behind
        log.info("stage_started", stage=stage.name, force=force)
        if stage.uses_gpu and stage.applies_vram_limit:
            gpu.apply_vram_limit(settings)  # before the first allocation (KAN-20)
            gpu.reset_peak_memory()
            gpu_started = True
        ctx = StageContext(
            scan_dir=scan_dir,
            out_dir=run.out_dir,
            settings=settings,
            inputs=input_paths,
            accept_quality=accept_quality,
        )
        stage.run(ctx)
    except KeyboardInterrupt:
        run.error, run.error_code = INTERRUPTED, "common.interrupted"
        run.hints.append(INTERRUPTED_HINT)
        _collect(run, ctx, gpu_started)
        _finish(run, ExitCode.ERROR, acquiring)
        raise
    except StageError as exc:
        code, run.error, run.error_code = exc.exit_code, str(exc), exc.code
        run.hints.extend(exc.hints)
    except _OutsideScanError as exc:
        code = ExitCode.ERROR
        run.error = f"Eingabe '{exc}' liegt außerhalb des Scan-Verzeichnisses."
        run.error_code = "common.outside_scan"
        run.hints.extend(catalog.hints(run.error_code))
    except GpuLockError as exc:
        code, run.error = ExitCode.ERROR, exc.cause
        busy = isinstance(exc, GpuBusyError)
        run.error_code = "common.gpu_busy" if busy else "common.gpu_lock_unusable"
        run.hints.append(f"Abhilfe: {exc.remedy}")
    except gpu.GpuUnavailableError as exc:
        code, run.error = ExitCode.ERROR, exc.cause
        run.error_code = "common.gpu_unavailable"
        run.hints.append(f"Abhilfe: {exc.remedy}")
    except Exception as exc:
        run.error = f"{type(exc).__name__}: {exc}"
        if is_oom(exc):
            code = ExitCode.OOM
            ram = isinstance(exc, MemoryError)
            run.error_code = "common.ram_oom" if ram else "common.gpu_oom"
            run.hints.append(RAM_OOM_HINT if ram else GPU_OOM_HINT)
        else:
            code = ExitCode.ERROR
            run.error_code = "common.unexpected"
            run.hints.append(ERROR_HINT)
    _collect(run, ctx, gpu_started)
    return _finish(run, code, acquiring)


def _hash_inputs(run: _Run, input_paths: list[Path]) -> None:
    """Check that all inputs exist and (re)compute their hashes into ``run.inputs``."""
    missing = [p for p in input_paths if not p.exists()]
    if missing:
        names = ", ".join(run.relative(p) for p in missing)
        raise InputMissingError(f"Eingabe fehlt: {names}", [INPUT_MISSING_HINT])
    run.inputs = {run.relative(p): hash_path(p) for p in input_paths}


def _finish(run: _Run, code: ExitCode, acquiring: bool) -> StageResult:
    """Write the manifest, except for a failed or interrupted wait for the GPU lock.

    While waiting nothing of this run happened, so an existing manifest (possibly a valid
    cache from an earlier run) in ``out_dir`` must stay untouched.
    """
    if acquiring and (run.out_dir / MANIFEST_NAME).exists():
        log.info("stage_failed", stage=run.stage.name, exit_code=int(code), manifest_kept=True)
        return StageResult(exit_code=code, skipped=False, manifest=run.manifest(code))
    return run.finish(code)


def _collect(run: _Run, ctx: StageContext | None, gpu_started: bool) -> None:
    """Copy warnings/hints from the stage context and read the VRAM peak."""
    if ctx is not None:
        run.warnings = ctx.warnings + run.warnings
        run.hints = ctx.hints + run.hints
        run.metrics = ctx.metrics
        run.peak = ctx.peak_vram_mb
    if gpu_started:
        try:
            run.peak = gpu.peak_reserved_mib()
        except Exception:  # the measurement must never hide the stage result
            run.peak = None


# Module level: typer resolves the (postponed) annotations in the module namespace.
_ScanOption = Annotated[
    Path, typer.Option("--scan", help="Scan-Verzeichnis, z. B. workspace/<id>.")
]
_ProfileOption = Annotated[
    str | None, typer.Option("--profile", help="VRAM-Profil, z. B. low_vram_6gb.")
]
_ForceOption = Annotated[bool, typer.Option("--force", help="Cache ignorieren und neu berechnen.")]
_AcceptQualityOption = Annotated[
    bool,
    typer.Option(
        "--accept-quality",
        help="Bei roter Qualitätsampel trotzdem weiterverarbeiten (nur Warnung).",
    ),
]


def register_stage(
    app: typer.Typer, stage_cls: type[Stage], factory: Callable[[], Stage] | None = None
) -> None:
    """Add ``drone-scan <stage_cls.name> --scan --profile --force`` to ``app``.

    The stage is only instantiated when the command runs (``factory`` defaults to
    ``stage_cls``), so ``drone-scan --help`` stays fast.
    """
    make = factory or stage_cls
    name = stage_cls.name
    if stage_cls.quality_override:

        @app.command(name)
        def command_with_override(
            scan: _ScanOption,
            profile: _ProfileOption = None,
            force: _ForceOption = False,
            accept_quality: _AcceptQualityOption = False,
        ) -> None:
            _run_command(make, name, scan, profile, force, accept_quality)

    else:

        @app.command(name)
        def command(
            scan: _ScanOption, profile: _ProfileOption = None, force: _ForceOption = False
        ) -> None:
            _run_command(make, name, scan, profile, force, accept_quality=False)


def _run_command(
    make: Callable[[], Stage],
    name: str,
    scan: Path,
    profile: str | None,
    force: bool,
    accept_quality: bool,
) -> None:
    try:
        settings = load_settings(profile)
    except ProfileError as exc:
        typer.echo("Fehlercode: cli.usage (docs/fehlercodes.md)", err=True)
        raise typer.BadParameter(str(exc), param_hint="--profile / DRONESCAN_PROFILE") from exc
    except ValidationError as exc:
        typer.echo(describe_validation_error(exc, profile), err=True)
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc
    result = run_stage(make(), scan, settings, force=force, accept_quality=accept_quality)
    manifest = result.manifest
    failed = result.exit_code is not ExitCode.OK
    if result.skipped:
        typer.echo(f"{name}: unverändert, übersprungen (Cache). Neu rechnen mit --force.")
    elif failed:
        typer.echo(f"{name}: {manifest.error}", err=True)
    else:
        typer.echo(f"{name}: fertig.")
    for warning in manifest.warnings:
        typer.echo(f"Warnung: {warning}", err=True)
    for hint in manifest.hints:
        typer.echo(f"Hinweis: {hint}", err=failed)
    if failed and manifest.error_code:
        typer.echo(f"Fehlercode: {manifest.error_code} (docs/fehlercodes.md)", err=True)
    raise typer.Exit(code=int(result.exit_code))
