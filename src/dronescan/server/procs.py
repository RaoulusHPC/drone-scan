# SPDX-License-Identifier: AGPL-3.0-or-later
"""Find and stop stage processes that outlived a hard-killed server (KAN-82).

The queue records the process group id of a running stage together with the start time of
its leader (``/proc/<pid>/stat``, clock ticks since boot). After a crash of the server the
stage keeps running in its own process group. On the next start the group is only signalled
when the leader can be verified: it exists, leads the recorded group, started at the
recorded time (so the pid was not reused) and its command line contains the stage marker
(``dronescan``). Without ``/proc`` nothing can be verified and nothing is killed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import time
from pathlib import Path

import structlog

_PROC = Path("/proc")
_POLL_S = 0.05
_STARTTIME_INDEX = 19  # field 22 of /proc/<pid>/stat, counted after "pid (comm)"

log = structlog.get_logger(__name__)


def _stat(pid: int) -> tuple[str, int, int] | None:
    """State, process group and start time of ``pid``; None if it cannot be read."""
    try:
        raw = (_PROC / str(pid) / "stat").read_text()
        fields = raw.rsplit(")", 1)[1].split()
        return fields[0], int(fields[2]), int(fields[_STARTTIME_INDEX])
    except (OSError, IndexError, ValueError):
        return None


def process_start_ticks(pid: int) -> int | None:
    """Start time of ``pid`` in clock ticks since boot (identifies the process, not the pid)."""
    stat = _stat(pid)
    return None if stat is None else stat[2]


def is_stage_process(pgid: int, started: int, marker: str) -> bool:
    """True if ``pgid`` is the live, verified leader of a stage process group."""
    stat = _stat(pgid)
    if stat is None or stat[0] in ("Z", "X") or stat[1] != pgid or stat[2] != started:
        return False
    try:
        cmdline = (_PROC / str(pgid) / "cmdline").read_bytes().decode(errors="replace")
    except OSError:
        return False
    return marker in cmdline


def stop_stage_group(pgid: int, started: int, marker: str, grace_s: float) -> bool:
    """SIGINT the verified group, SIGKILL after ``grace_s``; True if a process was signalled."""
    if not is_stage_process(pgid, started, marker):
        return False
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGINT)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if not is_stage_process(pgid, started, marker):
            return True
        time.sleep(_POLL_S)
    if is_stage_process(pgid, started, marker):  # verify again right before the hard kill
        log.warning("orphan_stage_killed", pgid=pgid)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)
        for _ in range(int(grace_s / _POLL_S) + 1):  # the job may be resumed right after this
            if not is_stage_process(pgid, started, marker):
                break
            time.sleep(_POLL_S)
    return True
