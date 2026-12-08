# SPDX-License-Identifier: AGPL-3.0-or-later
"""Command line interface `drone-scan`.

Pipeline stage commands (`ingest`, `sfm`, `recon`, ...) are added by their own stories
via `dronescan.common.stage.register_stage(app, StageClass)`.
User-facing texts are German, code and identifiers English (CLAUDE.md).
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, cast

import typer
import yaml
from pydantic import ValidationError

from dronescan import __version__
from dronescan.capture.camera import (
    CameraError,
    available_cameras,
    is_camera_name,
    load_camera,
    write_camera,
)
from dronescan.capture.scan import ScanError, add_flight, create_scan, resolve_scan_dir
from dronescan.common import error_catalog as catalog
from dronescan.common.camera_models import CAMERA_MODELS
from dronescan.common.config import (
    ProfileError,
    Settings,
    describe_validation_error,
    load_settings,
)
from dronescan.common.logging import configure_logging
from dronescan.common.models_lock import ModelsLock, load_models_lock, model_status
from dronescan.common.stage import ExitCode, register_stage
from dronescan.export.stage import CompressStage
from dronescan.ingest.stage import IngestStage
from dronescan.recon.stage import ReconStage
from dronescan.server import is_loopback
from dronescan.sfm.stage import SfmStage

app = typer.Typer(
    name="drone-scan",
    help="Drohnen- oder Smartphone-Video → 3D-Modell eines Innenraums (Gaussian Splatting).",
    no_args_is_help=True,
    add_completion=False,
)


def _echo_code(code: str) -> None:
    """Print the catalog code of a failure (docs/fehlercodes.md explains cause and remedy)."""
    typer.echo(f"Fehlercode: {code} (docs/fehlercodes.md)", err=True)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"drone-scan {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Version anzeigen und beenden.",
        ),
    ] = False,
) -> None:
    """Lokale Pipeline für 3D-Scans von Innenräumen."""
    configure_logging()


@app.command("config")
def show_config(
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="VRAM-Profil, z. B. low_vram_6gb oder default_8gb (Standard: DRONESCAN_PROFILE).",
        ),
    ] = None,
) -> None:
    """Wirksame Konfiguration (Profil + Umgebungsvariablen) als JSON anzeigen."""
    try:
        settings = load_settings(profile)
    except ProfileError as exc:
        _echo_code("cli.usage")
        raise typer.BadParameter(str(exc), param_hint="--profile / DRONESCAN_PROFILE") from exc
    except ValidationError as exc:
        typer.echo(describe_validation_error(exc, profile), err=True)
        _echo_code("cli.config_invalid")
        raise typer.Exit(code=1) from exc
    typer.echo(settings.model_dump_json(indent=2))


WorkspaceOption = Annotated[
    Path,
    typer.Option(
        "--workspace",
        envvar="DRONESCAN_WORKSPACE_DIR",
        help="Workspace-Verzeichnis mit allen Scans.",
    ),
]

scan_app = typer.Typer(help="Scans anlegen.", no_args_is_help=True)
flight_app = typer.Typer(help="Flüge (Videos) zu einem Scan hinzufügen.", no_args_is_help=True)
camera_app = typer.Typer(help="Kameraprofile anzeigen und kalibrieren.", no_args_is_help=True)
models_app = typer.Typer(
    help="Modellgewichte aus models.lock (einmaliger Download, danach offline).",
    no_args_is_help=True,
)
app.add_typer(scan_app, name="scan")
app.add_typer(flight_app, name="flight")
app.add_typer(camera_app, name="camera")
lan_app = typer.Typer(
    help="Zugriff vom Handy im WLAN: Zertifikat und Kopplung (ADR-0013, docs/lan-handy.md).",
    no_args_is_help=True,
)
app.add_typer(models_app, name="models")
app.add_typer(lan_app, name="lan")


@scan_app.command("create")
def scan_create(
    name: Annotated[str, typer.Argument(help="Name des Scans, z. B. 'Haus Muster EG'.")],
    workspace: WorkspaceOption = Path("workspace"),
) -> None:
    """Neuen Scan anlegen (workspace/<id>/scan.yaml)."""
    try:
        meta = create_scan(workspace, name)
    except ScanError as exc:
        raise typer.BadParameter(str(exc), param_hint="NAME") from exc
    typer.echo(f"Scan angelegt: {meta.id}")


def _format_bytes(count: int) -> str:
    """Like the scan overview of the PWA (1024-based): "1,23 GB", "45,6 MB" or "12 kB"."""
    gib, mib = 1024**3, 1024**2
    if count < mib:
        return f"{max(1, math.ceil(count / 1024))} kB"
    text = f"{count / gib:.2f} GB" if count >= gib else f"{count / mib:.1f} MB"
    return text.replace(".", ",")


@contextlib.contextmanager
def _no_server(workspace: Path, code: str = "cli.cleanup_server_running") -> Iterator[None]:
    """Hold the server lock of ``workspace`` while cleaning or deleting, so no server runs a job
    meanwhile (a server started meanwhile refuses to start); exit 1 with ``code`` if a server
    holds it."""
    from dronescan.server.queue import SERVER_LOCK  # the server modules only when needed

    with (workspace / SERVER_LOCK).open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            typer.echo(catalog.cause(code), err=True)
            for hint in catalog.hints(code):
                typer.echo(hint, err=True)
            _echo_code(code)
            raise typer.Exit(code=int(ExitCode.ERROR)) from None
        yield


@scan_app.command("clean")
def scan_clean(
    scan: Annotated[str, typer.Argument(help="Scan-ID oder Pfad zum Scan-Verzeichnis.")],
    workspace: WorkspaceOption = Path("workspace"),
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Nur anzeigen, was frei würde; nichts löschen.")
    ] = False,
) -> None:
    """Zwischenstände löschen (Einzelbilder, COLMAP-Datenbank, Trainingsdaten), Ergebnisse bleiben.

    Videos, Kameraposen, die Begehung und alle Berichte bleiben erhalten. Die nächste
    Verarbeitung rechnet alle Stufen neu.
    """
    from dronescan.server.cleanup import AREA_LABELS, clean_scan, plan_cleanup

    try:
        scan_dir = resolve_scan_dir(workspace, scan)
        with _no_server(scan_dir.resolve().parent):
            result = plan_cleanup(scan_dir) if dry_run else clean_scan(scan_dir)
    except ScanError as exc:
        typer.echo(str(exc), err=True)
        _echo_code("capture.scan_invalid")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING)) from exc
    except OSError as exc:
        typer.echo(catalog.cause("server.cleanup_failed"), err=True)
        typer.echo(catalog.hint("server.cleanup_failed"), err=True)
        _echo_code("server.cleanup_failed")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc
    if not result.areas:
        typer.echo("Keine Zwischenstände vorhanden, nichts zu löschen.")
    else:
        verb = "Würde freigeben" if dry_run else "Freigegeben"
        typer.echo(f"{verb}: {_format_bytes(result.freed_bytes)}")
        for area, count in result.areas.items():
            typer.echo(f"  {AREA_LABELS[area]} ({area}): {_format_bytes(count)}")
        typer.echo(
            "Die nächste Verarbeitung rechnet alle Stufen neu."
            if dry_run
            else "Videos, Kameraposen, Berichte und Begehung bleiben erhalten. "
            "Die nächste Verarbeitung rechnet alle Stufen neu."
        )
    label = "Speicherbedarf" if dry_run else "Speicherbedarf jetzt"
    typer.echo(f"{label}: {_format_bytes(result.size_bytes)}")


@scan_app.command("delete")
def scan_delete(
    scan: Annotated[str, typer.Argument(help="Scan-ID (Ordnername im Workspace).")],
    workspace: WorkspaceOption = Path("workspace"),
    yes: Annotated[
        bool, typer.Option("--yes", help="Ohne Rückfrage löschen (für Skripte).")
    ] = False,
) -> None:
    """Scan endgültig löschen: Videos, Einzelbilder, Modelle, Zwischenstände und Job-Historie.

    Das lässt sich nicht rückgängig machen. Ohne --yes wird zur Bestätigung der Scan-Name
    abgefragt. Das Löschprotokoll (deletions.jsonl im Workspace) enthält keine Namen.
    """
    from dronescan.capture.scan import display_name, load_info, load_scan
    from dronescan.server.deletion import DeletionLogError, TakenOut, finish_deletion, take_out
    from dronescan.server.store import DB_NAME, JobStore

    try:
        scan_dir = resolve_scan_dir(workspace, scan)
        name = display_name(load_scan(scan_dir), load_info(scan_dir))
    except ScanError as exc:
        typer.echo(str(exc), err=True)
        _echo_code("capture.scan_invalid")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING)) from exc
    # only a scan directly in the workspace: its server lock and job history are checked there
    if scan_dir.absolute().parent.resolve() != workspace.resolve() or scan_dir.name in ("", ".."):
        typer.echo(catalog.cause("cli.delete_outside_workspace"), err=True)
        typer.echo(catalog.hint("cli.delete_outside_workspace"), err=True)
        _echo_code("cli.delete_outside_workspace")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING))
    if not yes:
        typer.echo(
            f"„{name}“ wird mit allen Videos, Einzelbildern, Modellen (auch der Begehung), "
            "Zwischenständen und der Job-Historie endgültig gelöscht."
        )
        typed = typer.prompt("Zur Bestätigung den Scan-Namen eingeben", default="")
        if typed.strip() != name.strip():  # same rule as the PWA (deleteConfirmed)
            typer.echo(catalog.cause("cli.delete_not_confirmed"), err=True)
            typer.echo(catalog.hint("cli.delete_not_confirmed"), err=True)
            _echo_code("cli.delete_not_confirmed")
            raise typer.Exit(code=int(ExitCode.ERROR))
    failure: str | None = None
    try:
        with _no_server(workspace, "cli.delete_server_running"):
            # history first (as the server does), also queued jobs: nothing runs for it later
            db = workspace / DB_NAME
            jobs = JobStore(db).delete_jobs(scan_dir.name) if db.exists() else 0
            trash = take_out(workspace, scan_dir.name)
            taken = TakenOut(trash=trash, jobs_removed=jobs)
            try:
                record = finish_deletion(workspace, taken, "cli")
            except DeletionLogError as exc:
                record, failure = exc.record, "server.deletion_log_failed"
    except ScanError as exc:  # deleted meanwhile (or unreadable)
        typer.echo(str(exc), err=True)
        _echo_code("capture.scan_invalid")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING)) from exc
    except OSError as exc:
        typer.echo(catalog.cause("server.scan_delete_failed"), err=True)
        typer.echo(catalog.hint("server.scan_delete_failed"), err=True)
        _echo_code("server.scan_delete_failed")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc
    typer.echo(
        f"Gelöscht: {record.files} Dateien ({_format_bytes(record.bytes)}), "
        f"{record.jobs_removed} Jobs. Löschprotokoll: {record.deletion_id}"
    )
    if failure is None and not record.complete:
        failure = "server.scan_delete_incomplete"
    if failure is not None:
        typer.echo(catalog.cause(failure), err=True)
        typer.echo(catalog.hint(failure), err=True)
        _echo_code(failure)
        raise typer.Exit(code=int(ExitCode.ERROR))


@flight_app.command("add")
def flight_add(
    scan: Annotated[str, typer.Argument(help="Scan-ID oder Pfad zum Scan-Verzeichnis.")],
    video: Annotated[Path, typer.Argument(help="Video eines Akkuflugs (MP4/MOV).")],
    workspace: WorkspaceOption = Path("workspace"),
    camera: Annotated[
        str | None,
        typer.Option(
            "--camera",
            help="Kameraprofil: Name (siehe `drone-scan camera list`) oder Pfad zu einer "
            "Profildatei. Ohne Angabe schätzt COLMAP die Kamera.",
        ),
    ] = None,
) -> None:
    """Video kopieren, Metadaten lesen und eine Flug-ID vergeben."""
    try:
        profile = load_camera(camera) if camera is not None else None
    except CameraError as exc:
        _echo_code("capture.camera_profile_invalid")
        raise typer.BadParameter(str(exc), param_hint="--camera") from exc
    try:
        flight = add_flight(resolve_scan_dir(workspace, scan), video, camera=profile)
    except ScanError as exc:
        typer.echo(str(exc), err=True)
        _echo_code("capture.scan_invalid")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING)) from exc
    typer.echo(
        f"Flug {flight.id} hinzugefügt: {flight.display_width}x{flight.display_height}, "
        f"{flight.fps:.2f} fps, {flight.duration_s:.1f} s, {flight.codec}"
        + (f", Kamera {profile.name}" if profile else "")
    )


@camera_app.command("list")
def camera_list() -> None:
    """Mitgelieferte Kameraprofile anzeigen."""
    for name in available_cameras():
        profile = load_camera(name)
        values = "mit Intrinsik" if profile.intrinsics else "Intrinsik schätzt COLMAP"
        typer.echo(f"{name}: {profile.model}, {values}. {profile.description}")


@camera_app.command("calibrate")
def camera_calibrate(
    video: Annotated[Path, typer.Argument(help="Video des Kalibriermusters.")],
    name: Annotated[
        str, typer.Option("--name", help="Name des Profils, z. B. 'mein_handy' (a-z, 0-9, _ -).")
    ],
    cols: Annotated[int, typer.Option("--cols", min=3, help="Felder (Quadrate) waagrecht.")],
    rows: Annotated[int, typer.Option("--rows", min=3, help="Felder (Quadrate) senkrecht.")],
    square_mm: Annotated[
        float, typer.Option("--square-mm", min=0.1, help="Gemessene Kantenlänge eines Felds (mm).")
    ],
    pattern: Annotated[
        str, typer.Option("--pattern", help="Muster: chessboard oder charuco.")
    ] = "chessboard",
    marker_mm: Annotated[
        float | None,
        typer.Option("--marker-mm", min=0.1, help="ChArUco: Kantenlänge eines Markers (mm)."),
    ] = None,
    dictionary: Annotated[
        str, typer.Option("--dictionary", help="ChArUco: ArUco-Wörterbuch.")
    ] = "DICT_5X5_100",
    model: Annotated[
        str,
        typer.Option(
            "--model",
            help=f"COLMAP-Kameramodell: {', '.join(CAMERA_MODELS)} (Fisheye: OPENCV_FISHEYE).",
        ),
    ] = "OPENCV",
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Zieldatei (Standard: <name>.yaml im aktuellen Ordner)."),
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Konfigurationsprofil, z. B. low_vram_6gb.")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Vorhandene Zieldatei ersetzen.")] = False,
) -> None:
    """Kamera mit einem Schachbrett- oder ChArUco-Video kalibrieren (optional)."""
    from dronescan.capture.calibration import Board, CalibrationError, Pattern, calibrate

    if not is_camera_name(name):
        raise typer.BadParameter(
            "Nur Kleinbuchstaben, Ziffern, '_' und '-' verwenden.", param_hint="--name"
        )
    if pattern not in ("chessboard", "charuco"):
        raise typer.BadParameter("chessboard oder charuco angeben.", param_hint="--pattern")
    if model not in CAMERA_MODELS:
        raise typer.BadParameter(f"Eines von {', '.join(CAMERA_MODELS)}.", param_hint="--model")
    target = output or Path(f"{name}.yaml")
    if target.exists() and not force:
        raise typer.BadParameter(
            f"'{target.name}' existiert bereits. Abhilfe: --force oder eine andere --output.",
            param_hint="--output",
        )
    try:
        settings = load_settings(profile)
    except ProfileError as exc:
        _echo_code("cli.usage")
        raise typer.BadParameter(str(exc), param_hint="--profile / DRONESCAN_PROFILE") from exc
    except ValidationError as exc:
        typer.echo(describe_validation_error(exc, profile), err=True)
        _echo_code("cli.config_invalid")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc
    board = Board(cast(Pattern, pattern), cols, rows, square_mm, marker_mm, dictionary)
    try:
        result = calibrate(video, board, model, name, settings.calibration)
    except CalibrationError as exc:
        typer.echo(f"Kalibrierung: {exc}", err=True)
        for hint in exc.hints:
            typer.echo(f"Hinweis: {hint}", err=True)
        _echo_code(exc.code)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    try:
        write_camera(result.profile, target)
    except OSError as exc:
        typer.echo(
            f"Kameraprofil '{target.name}' konnte nicht geschrieben werden. Abhilfe: Zielordner "
            "und Schreibrechte prüfen oder mit --output einen anderen Pfad angeben.",
            err=True,
        )
        _echo_code("capture.calibration_write_failed")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc
    typer.echo(
        f"Kameraprofil gespeichert: {target.name} ({result.profile.model}, "
        f"{result.views} Ansichten, Restfehler {result.profile.rms_error_px:.3f} px). "
        f"Verwenden mit `drone-scan flight add <scan> <video> --camera {target}`."
    )


LockOption = Annotated[
    Path,
    typer.Option("--lock", envvar="DRONESCAN_MODELS_LOCK", help="Modell-Registry models.lock."),
]
ModelsDirOption = Annotated[
    Path,
    typer.Option(
        "--models-dir",
        envvar="DRONESCAN_MODELS_DIR",
        help="Verzeichnis der heruntergeladenen Modellgewichte.",
    ),
]


def _read_lock(lock: Path) -> ModelsLock:
    if not lock.is_file():
        typer.echo(
            f"'{lock}' nicht gefunden. Abhilfe: im Repository-Verzeichnis ausführen oder den "
            "Pfad mit --lock bzw. DRONESCAN_MODELS_LOCK angeben.",
            err=True,
        )
        _echo_code("models.lock_missing")
        raise typer.Exit(code=int(ExitCode.INPUT_MISSING))
    try:
        return load_models_lock(lock)
    except (ValueError, OSError, yaml.YAMLError) as exc:  # ValidationError is a ValueError
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        typer.echo(
            f"'{lock.name}' ist ungültig ({detail}). Abhilfe: jedes Modell braucht name, "
            "version, source, url (https), sha256, weights_license und code_license.",
            err=True,
        )
        _echo_code("models.lock_invalid")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc


@models_app.command("list")
def models_list(
    lock: LockOption = Path("models.lock"), models_dir: ModelsDirOption = Path("models")
) -> None:
    """Modelle aus models.lock mit Lizenzen und lokalem Status anzeigen (offline)."""
    registry = _read_lock(lock)
    if not registry.models:
        typer.echo("models.lock enthält keine Modelle.")
    for entry in registry.models:
        typer.echo(
            f"{entry.name} {entry.version}: {model_status(entry, models_dir)}, Gewichte "
            f"{entry.weights_license}, Code {entry.code_license}, Quelle {entry.source}"
        )


@models_app.command("pull")
def models_pull(
    names: Annotated[
        list[str] | None,
        typer.Argument(help="Modellnamen aus models.lock (Standard: alle)."),
    ] = None,
    lock: LockOption = Path("models.lock"),
    models_dir: ModelsDirOption = Path("models"),
    force: Annotated[
        bool, typer.Option("--force", help="Auch gültige, vorhandene Dateien neu laden.")
    ] = False,
) -> None:
    """Gelistete Modelle einmalig herunterladen und per SHA-256 prüfen.

    Einziger Netzwerkzugriff von drone-scan; eine Hash-Abweichung bricht ab.
    """
    from dronescan.common.models_pull import PullError, pull_model

    registry = _read_lock(lock)
    unknown = [name for name in names or [] if registry.get(name) is None]
    if unknown:
        _echo_code("models.unknown_name")
        known = ", ".join(m.name for m in registry.models) or "keine"
        raise typer.BadParameter(
            f"Nicht in models.lock: {', '.join(unknown)}. Gelistet: {known}. Abhilfe: nur "
            "gelistete Modelle laden; neue Einträge prüft der PO (Lizenz der Gewichte).",
            param_hint="NAMES",
        )
    entries = [e for e in registry.models if not names or e.name in names]
    if not entries:
        typer.echo("models.lock enthält keine Modelle, nichts zu laden.")
        return
    for entry in entries:
        typer.echo(f"{entry.name} {entry.version} ({entry.weights_license}) …")
        try:
            result = pull_model(entry, models_dir, force=force, progress=typer.echo)
        except PullError as exc:
            typer.echo(str(exc), err=True)
            _echo_code(exc.code)
            raise typer.Exit(code=int(ExitCode.ERROR)) from exc
        typer.echo(f"{entry.name}: {result}, SHA-256 geprüft.")


def _server_settings(profile: str | None) -> Settings:
    """Settings for `serve` and `lan`; usage/config errors end the command."""
    try:
        return load_settings(profile)
    except ProfileError as exc:
        _echo_code("cli.usage")
        raise typer.BadParameter(str(exc), param_hint="--profile / DRONESCAN_PROFILE") from exc
    except ValidationError as exc:
        typer.echo(describe_validation_error(exc, profile), err=True)
        _echo_code("cli.config_invalid")
        raise typer.Exit(code=int(ExitCode.ERROR)) from exc


def _missing_server_extra(exc: ImportError) -> typer.Exit:
    typer.echo(
        f"{catalog.cause('server.extra_missing')} {catalog.hint('server.extra_missing')}",
        err=True,
    )
    _echo_code("server.extra_missing")
    return typer.Exit(code=int(ExitCode.ERROR))


def _lan_failure(code: str, detail: str = "") -> typer.Exit:
    """Message of a LAN error (cause, detail, remedy); usage errors exit 2, others 1."""
    error = catalog.get(code)
    suffix = f" ({detail})" if detail else ""
    typer.echo(f"{error.cause}{suffix} {catalog.hint(code)}", err=True)
    _echo_code(code)
    return typer.Exit(code=error.exit_code)


def _lan_host(host: str | None) -> str:
    """Explicit --host or the address of the default route; only concrete private addresses."""
    from dronescan.server.lan import is_lan_ip, lan_address

    address = host or lan_address()
    if address is None:
        raise _lan_failure("server.lan_address_unknown")
    address = address.strip("[]").lower()
    if not is_lan_ip(address):
        raise _lan_failure("server.lan_address_invalid", address)
    return str(ipaddress.ip_address(address))  # canonical, as in the certificate and Host


def _echo_pairing(url: str, ttl_min: float) -> None:
    from dronescan.server.lan import qr_text

    typer.echo(f"Handy koppeln: QR-Code scannen (einmalig, {ttl_min:g} min gültig):")
    typer.echo(qr_text(url))
    typer.echo(url)


PortOption = Annotated[
    int | None, typer.Option("--port", min=1, max=65535, help="Port (Standard: server.port).")
]
ProfileOption = Annotated[
    str | None, typer.Option("--profile", help="Profil (Standard: DRONESCAN_PROFILE).")
]


@app.command("serve")
def serve(
    workspace: WorkspaceOption = Path("workspace"),
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help="Adresse (Standard: server.host, nur localhost). Mit --lan: die LAN-Adresse "
            "dieses Rechners (Standard: Adresse der Standardroute).",
        ),
    ] = None,
    port: PortOption = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="Profil des Servers und Standardprofil der Jobs."),
    ] = None,
    lan: Annotated[
        bool,
        typer.Option(
            "--lan",
            help="Auch im WLAN erreichbar: HTTPS mit lokaler CA, Zugriff nur für gekoppelte "
            "Geräte (QR-Code), docs/lan-handy.md.",
        ),
    ] = False,
) -> None:
    """Lokalen API-Server mit Job-Queue und PWA starten (nur localhost, mit --lan auch im WLAN)."""
    settings = _server_settings(profile)
    listen = port or settings.server.port
    if lan:
        _serve_lan(workspace, _lan_host(host), listen, settings)
        return
    bind = host or settings.server.host
    if not is_loopback(bind):
        _echo_code("server.not_loopback")
        raise typer.BadParameter(
            f"'{bind}' ist keine localhost-Adresse. {catalog.hint('server.not_loopback')}",
            param_hint="--host / DRONESCAN_SERVER__HOST",
        )
    try:
        import uvicorn

        from dronescan.server.api import create_app
    except ImportError as exc:
        raise _missing_server_extra(exc) from exc
    typer.echo(f"drone-scan-Server: http://{bind}:{listen}/ (Strg+C beendet)")
    # No access log: request paths contain scan ids, which may be names of people (CLAUDE.md).
    # Open SSE streams follow running jobs: after the grace time uvicorn closes them, so Ctrl+C
    # reaches the lifespan shutdown, which interrupts the running job (resumable).
    uvicorn.run(
        create_app(workspace, settings),
        host=bind,
        port=listen,
        access_log=False,
        log_level="warning",
        timeout_graceful_shutdown=int(settings.server.shutdown_grace_s),
    )


def _serve_lan(workspace: Path, lan_host: str, listen: int, settings: Settings) -> None:
    """`serve --lan` (ADR-0013): TLS on the LAN address and 127.0.0.1, pairing QR code."""
    try:
        import uvicorn

        from dronescan.server.api import DEFAULT_VIEWER_DIR, create_app
        from dronescan.server.lan import (
            LanAccess,
            LanError,
            LanState,
            bind_socket,
            ensure_certs,
            lan_dir,
            pairing_url,
        )
    except ImportError as exc:
        raise _missing_server_extra(exc) from exc
    server = settings.server
    if not ((server.viewer_dir or DEFAULT_VIEWER_DIR) / "index.html").is_file():
        # Without the PWA the pairing redirect leads nowhere: fail instead of only warning.
        raise _lan_failure("server.viewer_missing")  # no path in the message (may hold names)
    directory = lan_dir()
    try:
        certs = ensure_certs(
            directory,
            [lan_host],
            server.lan_ca_days,
            server.lan_cert_days,
            server.lan_cert_renew_days,
        )
        sockets = [bind_socket("127.0.0.1", listen), bind_socket(lan_host, listen)]
    except LanError as exc:
        raise _lan_failure(exc.code, exc.detail) from exc
    if certs.created_ca:
        typer.echo(
            f"Neue lokale CA erzeugt: {certs.ca_cert}. Auf dem Handy einmalig installieren "
            "(docs/lan-handy.md)."
        )
    typer.echo(f"CA-Fingerabdruck (SHA-256): {certs.ca_fingerprint}")
    typer.echo(f"CA zum Installieren: https://{lan_host}:{listen}/ca.crt")
    token, _ = LanState(directory).issue_pairing_token(server.lan_pair_ttl_min * 60)
    _echo_pairing(pairing_url(lan_host, listen, token), server.lan_pair_ttl_min)
    typer.echo(f"drone-scan-Server: https://{lan_host}:{listen}/ und https://127.0.0.1:{listen}/")
    typer.echo("Weitere Geräte: `drone-scan lan pair`. Strg+C beendet.")
    config = uvicorn.Config(
        create_app(workspace, settings, lan=LanAccess(lan_host, listen, directory)),
        ssl_certfile=str(certs.server_cert),
        ssl_keyfile=str(certs.server_key),
        access_log=False,  # the pairing token is in the URL of /pair (ADR-0013, condition 1)
        log_level="warning",
        proxy_headers=False,  # the client address decides about pairing: never from headers
        timeout_graceful_shutdown=int(server.shutdown_grace_s),
    )
    uvicorn.Server(config).run(sockets=sockets)


@lan_app.command("cert")
def lan_cert(
    host: Annotated[
        list[str] | None,
        typer.Option(
            "--host",
            help="LAN-Adresse oder Name dieses Rechners, mehrfach möglich (Standard: Adresse "
            "der Standardroute).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Neue CA erzeugen (auf dem Handy neu installieren)."),
    ] = False,
    profile: ProfileOption = None,
) -> None:
    """Lokale CA und Serverzertifikat für `serve --lan` erzeugen bzw. erneuern."""
    settings = _server_settings(profile)
    try:
        from dronescan.server.lan import LanError, ensure_certs, lan_dir
    except ImportError as exc:
        raise _missing_server_extra(exc) from exc
    hosts = [_lan_host(h) for h in host] if host else [_lan_host(None)]
    server = settings.server
    try:
        certs = ensure_certs(
            lan_dir(),
            hosts,
            server.lan_ca_days,
            server.lan_cert_days,
            server.lan_cert_renew_days,
            force=force,
        )
    except LanError as exc:
        raise _lan_failure(exc.code, exc.detail) from exc
    if certs.created_ca:
        typer.echo("Neue lokale CA erzeugt: auf dem Handy installieren (docs/lan-handy.md).")
    typer.echo(
        "Serverzertifikat neu ausgestellt." if certs.renewed else "Zertifikate sind aktuell."
    )
    typer.echo(f"CA-Zertifikat: {certs.ca_cert}")
    typer.echo(f"CA-Fingerabdruck (SHA-256): {certs.ca_fingerprint}")
    typer.echo(f"Adressen: {', '.join(certs.hosts)}")
    typer.echo(f"Serverzertifikat gültig bis: {certs.not_after:%Y-%m-%d}")


@lan_app.command("pair")
def lan_pair(
    host: Annotated[
        str | None,
        typer.Option("--host", help="LAN-Adresse des Servers (Standard: Standardroute)."),
    ] = None,
    port: PortOption = None,
    profile: ProfileOption = None,
) -> None:
    """Neuen Kopplungscode (QR) für ein weiteres Gerät ausgeben (Server mit --lan)."""
    settings = _server_settings(profile)
    try:
        from dronescan.server.lan import LanState, lan_dir, pairing_url
    except ImportError as exc:
        raise _missing_server_extra(exc) from exc
    lan_host = _lan_host(host)
    ttl_min = settings.server.lan_pair_ttl_min
    token, _ = LanState(lan_dir()).issue_pairing_token(ttl_min * 60)
    _echo_pairing(pairing_url(lan_host, port or settings.server.port, token), ttl_min)


@lan_app.command("unpair")
def lan_unpair() -> None:
    """Alle gekoppelten Geräte entfernen und offene Kopplungscodes ungültig machen."""
    try:
        from dronescan.server.lan import LanState, lan_dir
    except ImportError as exc:
        raise _missing_server_extra(exc) from exc
    count = LanState(lan_dir()).revoke_all()
    typer.echo(f"{count} Kopplung(en) entfernt. Geräte müssen neu gekoppelt werden.")


register_stage(app, IngestStage)
register_stage(app, SfmStage)
register_stage(app, ReconStage)
register_stage(app, CompressStage)
