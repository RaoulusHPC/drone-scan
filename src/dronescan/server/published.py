# SPDX-License-Identifier: AGPL-3.0-or-later
"""Published model of a scan (KAN-91): the walkthrough the viewer opens.

A job recomputes ``compress/scene.spz`` and ``ingest/manifest.json`` in place; while it waits,
runs or after it failed, those are missing or belong to a different state. So the server
publishes a copy after each successful job and the viewer only ever loads published copies::

    <scan>/model/current.json          pointer: version, "Stand vom", preview flag (KAN-100)
    <scan>/model/<version>/scene.spz   immutable once the version directory exists
    <scan>/model/<version>/quality.json  copy of ingest/manifest.json (quality ampel)

A new version is written into a hidden directory, synced, renamed into place and only then
``current.json`` is switched with ``os.replace``. A viewer therefore never sees a half written
file; a viewer that opened the previous version keeps it, because only the current and the
previous version are kept. The stage contract and the compress cache are not involved.

The scene is copied, not hard-linked: a link would make the published version depend on every
writer of ``compress/scene.spz`` replacing the file instead of rewriting it in place.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import structlog
from pydantic import BaseModel, Field, ValidationError

from dronescan.capture.scan import SCAN_FILE
from dronescan.common.config import ProfileError, load_settings
from dronescan.common.stage import MANIFEST_NAME, Manifest, load_manifest

MODEL_DIR = "model"
CURRENT = "current.json"
SCENE_FILE = "scene.spz"
QUALITY_FILE = "quality.json"
MODEL_FILES = (SCENE_FILE, QUALITY_FILE)
"""Files of one version, served by the API; nothing else is."""
VERSION = re.compile(r"^v[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}$")
_TMP_PREFIX = ".tmp-"
LOCK_FILE = ".lock"

log = structlog.get_logger(__name__)


class PublishedModel(BaseModel):
    version: str = Field(description="Directory name under model/; changes with every publication.")
    finished: datetime = Field(description="When compress built this scene (shown as 'Stand vom').")
    preview: bool = Field(
        default=False,
        description="Computed with a quick preview profile (KAN-100); the viewer marks it.",
    )


def current_model(scan_dir: Path) -> PublishedModel | None:
    """The published model, or None if the scan never had one (or it is incomplete)."""
    try:
        model = PublishedModel.model_validate_json((scan_dir / MODEL_DIR / CURRENT).read_bytes())
    except (OSError, ValidationError):
        return None
    if not VERSION.fullmatch(model.version):
        return None
    version_dir = scan_dir / MODEL_DIR / model.version
    return model if (version_dir / SCENE_FILE).is_file() else None


def model_file(scan_dir: Path, version: str, name: str) -> Path | None:
    """Path of a served file of ``version``; None for unknown names, versions or files."""
    if not VERSION.fullmatch(version) or name not in MODEL_FILES:
        return None
    path = scan_dir / MODEL_DIR / version / name
    return path if path.is_file() else None


def _ok_compress(scan_dir: Path) -> Manifest | None:
    manifest = load_manifest(scan_dir / "compress" / MANIFEST_NAME)
    scene = scan_dir / "compress" / SCENE_FILE
    ok = manifest is not None and manifest.status == "ok" and scene.is_file()
    return manifest if ok else None


def _is_preview(scan_dir: Path, compress: Manifest) -> bool:
    """Whether the scene was trained with a preview profile (KAN-100): the profile of the recon
    run the compress result was built from (the compress profile if recon is newer or failed).
    A profile that no longer loads counts as full quality."""
    recon = load_manifest(scan_dir / "recon" / MANIFEST_NAME)
    usable = recon is not None and recon.status == "ok" and recon.finished <= compress.finished
    profile = recon.profile if recon is not None and usable else compress.profile
    try:
        return load_settings(profile).preview
    except (ProfileError, ValidationError):
        return False


def is_published(scan_dir: Path) -> bool:
    """True if there is no newer successful compress result than the published model."""
    manifest = _ok_compress(scan_dir)
    model = current_model(scan_dir)
    return manifest is None or (model is not None and model.finished >= manifest.finished)


def _copy_synced(source: Path, target: Path) -> None:
    shutil.copyfile(source, target)
    with target.open("rb") as handle:
        os.fsync(handle.fileno())


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_current(models: Path, model: PublishedModel) -> None:
    fd, tmp = tempfile.mkstemp(dir=models, prefix=_TMP_PREFIX, suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(model.model_dump_json())
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, models / CURRENT)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _sync_dir(models)


def _prune(models: Path, keep: set[str]) -> None:
    """Remove leftovers of interrupted publications and every version not in ``keep``
    (also one a crash left between its rename and the switch of ``current.json``)."""
    for entry in models.glob(f"{_TMP_PREFIX}*"):
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
    for entry in models.iterdir():
        if entry.is_dir() and VERSION.fullmatch(entry.name) and entry.name not in keep:
            shutil.rmtree(entry, ignore_errors=True)


@contextlib.contextmanager
def _scan_publish_lock(models: Path) -> Iterator[None]:
    """One publication per scan at a time (queue worker and API threads)."""
    with (models / LOCK_FILE).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def publish(scan_dir: Path) -> PublishedModel | None:
    """Publish the current compress result if it is newer than the published model.

    Returns the model that is current afterwards (None if there is none). Raises ``OSError``
    if the copy fails; the previous model then stays current. Aborts without switching if
    compress rewrote its result during the copy (a new job started meanwhile).
    """
    if is_published(scan_dir):
        return current_model(scan_dir)
    models = scan_dir / MODEL_DIR
    models.mkdir(exist_ok=True)  # no parents: a deleted scan is not recreated
    with _scan_publish_lock(models):
        manifest = _ok_compress(scan_dir)
        model = current_model(scan_dir)
        if manifest is None or (model is not None and model.finished >= manifest.finished):
            return model
        stamp = manifest.finished.strftime("%Y%m%dT%H%M%S%f")
        version = f"v{stamp}Z-{uuid.uuid4().hex[:8]}"
        tmp = Path(tempfile.mkdtemp(dir=models, prefix=_TMP_PREFIX))
        try:
            _copy_synced(scan_dir / "compress" / SCENE_FILE, tmp / SCENE_FILE)
            ingest = load_manifest(scan_dir / "ingest" / MANIFEST_NAME)
            if ingest is not None and ingest.finished <= manifest.finished:
                _copy_synced(scan_dir / "ingest" / MANIFEST_NAME, tmp / QUALITY_FILE)
            if load_manifest(scan_dir / "compress" / MANIFEST_NAME) != manifest:
                log.info("model_publish_skipped", reason="compress_changed")
                shutil.rmtree(tmp, ignore_errors=True)
                return model
            os.chmod(tmp, 0o755)
            _sync_dir(tmp)
            tmp.rename(models / version)
            _sync_dir(models)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        published = PublishedModel(
            version=version, finished=manifest.finished, preview=_is_preview(scan_dir, manifest)
        )
        _write_current(models, published)
        _prune(models, {version} | ({model.version} if model else set()))
        log.info("model_published", version=version)
        return published


def publish_pending(workspace: Path) -> int:
    """Publish every scan whose successful compress result is not published yet (CLI runs,
    scans from before KAN-91); called once at server start. Returns the count."""
    count = 0
    for scan_dir in workspace.iterdir() if workspace.is_dir() else []:
        if scan_dir.name.startswith(".") or not (scan_dir / SCAN_FILE).is_file():
            continue  # scans being deleted (.deleted-*) or no scan at all
        if is_published(scan_dir):
            continue
        try:
            if publish(scan_dir) is not None:
                count += 1
        except OSError:
            log.warning("model_publish_failed")
    if count:
        log.info("models_published_at_start", count=count)
    return count
