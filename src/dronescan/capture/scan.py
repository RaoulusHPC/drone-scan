# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scan directory and flight import (architecture §5.3).

``workspace/<scan_id>/scan.yaml`` lists the flights; each flight video is copied to
``flights/<flight_id>/video.<ext>``. ``scan.yaml`` is written atomically.

Name changes and notes (KAN-55) go to ``info.yaml`` next to it: ``scan.yaml`` is an input of
``ingest`` and ``sfm``, so editing it would invalidate their cached results.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from dronescan.capture.camera import CameraProfile
from dronescan.capture.probe import ProbeError, VideoMeta, probe_video

SCAN_FILE = "scan.yaml"
INFO_FILE = "info.yaml"
# Schema limits of info.yaml (like the field patterns), not tuning values: no profile setting.
NAME_MAX = 200
NOTES_MAX = 4000
LOCK_FILE = ".scan.lock"
_HASH_CHUNK = 1024 * 1024
_MAX_ID_TRIES = 1000


class ScanError(Exception):
    """Operation failed because of the input; the message names cause and remedy (German)."""


class FlightMeta(VideoMeta):
    id: str = Field(pattern=r"^f\d{2,}$")  # used as directory name by the stages
    source_name: str
    sha256: str
    added: datetime
    camera: CameraProfile | None = None  # copy of the profile; None: COLMAP estimates (KAN-29)


class ScanMeta(BaseModel):
    id: str
    name: str
    created: datetime
    flights: list[FlightMeta] = Field(default_factory=list)


class ScanInfo(BaseModel):
    """Labels editable after creation; no stage reads them."""

    name: str | None = Field(default=None, max_length=NAME_MAX, description="None: as created.")
    notes: str = Field(default="", max_length=NOTES_MAX)


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


def _write_scan(scan_dir: Path, meta: ScanMeta) -> None:
    _write_yaml(scan_dir / SCAN_FILE, meta)


def _write_yaml(path: Path, model: BaseModel) -> None:
    text = yaml.safe_dump(
        model.model_dump(mode="json"), sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".scan-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def scan_lock(scan_dir: Path) -> Iterator[None]:
    """Serialise read-modify-write of scan.yaml between imports, edits and deletion.

    Holders must re-read ``scan.yaml`` inside: the scan may have been deleted while waiting.
    """
    try:
        handle = (scan_dir / LOCK_FILE).open("a")
    except FileNotFoundError as exc:
        raise ScanError(
            f"Scan '{scan_dir.name}' gibt es nicht mehr (gelöscht). Abhilfe: Scan neu anlegen."
        ) from exc
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def create_scan(workspace: Path, name: str) -> ScanMeta:
    """Create ``workspace/<id>/scan.yaml``; the id is a slug of ``name`` (unique)."""
    slug = slugify(name)
    if not slug:
        raise ScanError(
            "Der Scan-Name enthält keine Buchstaben oder Ziffern. Abhilfe: einen Namen wie "
            "'Haus Muster EG' verwenden."
        )
    workspace.mkdir(parents=True, exist_ok=True)
    for index in range(1, _MAX_ID_TRIES):
        scan_id = slug if index == 1 else f"{slug}-{index}"
        scan_dir = workspace / scan_id
        try:
            scan_dir.mkdir()
        except FileExistsError:
            continue
        meta = ScanMeta(id=scan_id, name=name.strip(), created=datetime.now(UTC))
        _write_scan(scan_dir, meta)
        return meta
    raise ScanError(f"Zu viele Scans mit dem Namen '{slug}'. Abhilfe: einen anderen Namen wählen.")


def resolve_scan_dir(workspace: Path, scan: str) -> Path:
    """Accept a scan id (below ``workspace``) or a path to the scan directory."""
    for candidate in (workspace / scan, Path(scan)):
        if (candidate / SCAN_FILE).is_file():
            return candidate
    raise ScanError(
        f"Scan '{scan}' nicht gefunden. Abhilfe: zuerst `drone-scan scan create <name>` "
        "ausführen oder --workspace prüfen."
    )


def load_scan(scan_dir: Path) -> ScanMeta:
    try:
        data = yaml.safe_load((scan_dir / SCAN_FILE).read_text(encoding="utf-8"))
        return ScanMeta.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ScanError(
            f"{SCAN_FILE} in '{scan_dir.name}' ist nicht lesbar. Abhilfe: Datei prüfen oder Scan "
            "neu anlegen."
        ) from exc


def load_info(scan_dir: Path) -> ScanInfo:
    """Labels of the scan; defaults if ``info.yaml`` does not exist yet."""
    path = scan_dir / INFO_FILE
    if not path.exists():
        return ScanInfo()
    try:
        return ScanInfo.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ScanError(
            f"{INFO_FILE} in '{scan_dir.name}' ist nicht lesbar. Abhilfe: Datei löschen (Name "
            "und Notizen gehen verloren) oder reparieren."
        ) from exc


def update_info(scan_dir: Path, name: str | None = None, notes: str | None = None) -> ScanInfo:
    """Rename the scan and/or replace its notes; the id (directory name) stays the same."""
    if name is not None and not name.strip():
        raise ScanError("Der Name ist leer. Abhilfe: einen Namen wie 'Haus Muster EG' eingeben.")
    with scan_lock(scan_dir):
        load_scan(scan_dir)  # deleted while waiting for the lock?
        info = load_info(scan_dir)
        update: dict[str, str] = {}
        if name is not None:
            update["name"] = name.strip()
        if notes is not None:
            update["notes"] = notes.strip()
        try:
            info = ScanInfo.model_validate({**info.model_dump(), **update})
        except ValidationError as exc:
            raise ScanError(
                f"Name (höchstens {NAME_MAX} Zeichen) oder Notizen (höchstens {NOTES_MAX} "
                "Zeichen) sind zu lang. Abhilfe: kürzen."
            ) from exc
        _write_yaml(scan_dir / INFO_FILE, info)
    return info


def display_name(meta: ScanMeta, info: ScanInfo) -> str:
    return info.name or meta.name


def flight_video(scan_dir: Path, flight: FlightMeta) -> Path:
    """Path of the imported video (``flights/<id>/video.<ext>``); may not exist."""
    flight_dir = scan_dir / "flights" / flight.id
    return next(iter(sorted(flight_dir.glob("video.*"))), flight_dir / "video.mp4")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def add_flight(
    scan_dir: Path, video: Path, camera: CameraProfile | None = None, move: bool = False
) -> FlightMeta:
    """Validate ``video``, copy it into the scan and register it in ``scan.yaml``.

    ``camera`` is stored as a copy, so the scan stays reproducible if the profile changes.
    ``move`` moves instead of copying (server uploads: a temporary file on the same disk).
    """
    load_scan(scan_dir)  # fail early if scan.yaml is unreadable
    if not video.is_file():
        raise ScanError(f"Video '{video.name}' nicht gefunden. Abhilfe: Pfad prüfen.")
    try:
        probed = probe_video(video)
    except ProbeError as exc:
        raise ScanError(str(exc)) from exc

    scan_flights = scan_dir / "flights"
    with scan_lock(scan_dir):
        # Reload under the lock so flights added by parallel imports are kept; a scan deleted
        # meanwhile fails here (deletion renames the directory under this lock).
        meta = load_scan(scan_dir)
        created_flights_dir = not scan_flights.exists()
        flight_dir: Path | None = None
        try:
            number = len(meta.flights) + 1
            while flight_dir is None:
                flight_id = f"f{number:02d}"
                try:
                    (scan_flights / flight_id).mkdir(parents=True)
                    flight_dir = scan_flights / flight_id
                except FileExistsError:
                    number += 1
            target = flight_dir / f"video{video.suffix.lower() or '.mp4'}"
            if move:
                shutil.move(video, target)
            else:
                shutil.copyfile(video, target)
            flight = FlightMeta(
                **probed.model_dump(),
                id=flight_id,
                source_name=video.name,
                sha256=_sha256(target),
                added=datetime.now(UTC),
                camera=camera,
            )
            meta.flights.append(flight)
            _write_scan(scan_dir, meta)
        except OSError as exc:
            _cleanup(flight_dir, scan_flights, created_flights_dir)
            raise ScanError(
                f"'{video.name}' konnte nicht importiert werden ({exc.strerror or 'Dateifehler'}). "
                "Abhilfe: freien Speicherplatz und Leserechte prüfen."
            ) from exc
        except BaseException:
            _cleanup(flight_dir, scan_flights, created_flights_dir)
            raise
    return flight


def _cleanup(flight_dir: Path | None, flights_root: Path, remove_root: bool) -> None:
    if flight_dir is not None:
        shutil.rmtree(flight_dir, ignore_errors=True)
    if remove_root:
        with contextlib.suppress(OSError):  # another import may already use it
            flights_root.rmdir()
