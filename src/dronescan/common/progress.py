# SPDX-License-Identifier: AGPL-3.0-or-later
"""Progress of a running stage (KAN-93).

Long stages write ``<scan>/<stage>/progress/progress.json`` while they run: the current phase
and how many of its units are done (training iterations, keyframes). Numbers and fixed phase
names only, never paths or image content. The server reads the file to extrapolate the
remaining time (`dronescan.server.eta`). Writing is best effort: a full disk must not stop
the stage, and a reader sees either the old or the new file (atomic replace).
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, ValidationError

PROGRESS_DIR = "progress"  # own directory: the worker container mounts only this one
PROGRESS_NAME = "progress.json"
STARTED_NAME = "started"
"""Empty marker next to the progress file, written by the stage runner once a GPU stage got the
GPU lock after waiting for it: its modification time is when the stage really started."""


class StageProgress(BaseModel):
    """Content of ``progress.json``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: str = Field(pattern=r"^[a-z_]{1,32}$", description="Phase name, e.g. train or map.")
    done: NonNegativeInt
    total: PositiveInt

    @property
    def fraction(self) -> float:
        return min(1.0, self.done / self.total)


def progress_file(stage_dir: Path) -> Path:
    return stage_dir / PROGRESS_DIR / PROGRESS_NAME


def started_marker(stage_dir: Path) -> Path:
    return stage_dir / PROGRESS_DIR / STARTED_NAME


def mark_started(stage_dir: Path) -> None:
    """Best effort, like the progress file."""
    path = started_marker(stage_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        return


def write_progress(path: Path, phase: str, done: int, total: int) -> None:
    """Replace ``path`` atomically; errors are ignored (progress is only a display)."""
    try:
        text = StageProgress(phase=phase, done=done, total=total).model_dump_json()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".progress-", suffix=".tmp")
    except (OSError, ValidationError):
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def read_progress(path: Path) -> StageProgress | None:
    """The last written progress; None if there is none or it is unreadable."""
    try:
        return StageProgress.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, UnicodeDecodeError):
        return None
