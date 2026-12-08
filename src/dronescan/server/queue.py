# SPDX-License-Identifier: AGPL-3.0-or-later
"""Job queue: runs the stages of one job after another, one job at a time (KAN-52).

* Every stage runs as its own process ``python -m dronescan <stage> --scan ...`` in a new
  process group. The server process never touches the GPU: allocator limit, VRAM peak and
  structlog stay per stage process, and a crash of a stage cannot take the server down.
* GPU concurrency 1: the queue has exactly one worker thread, and the stage runner takes the
  GPU lock of its card (KAN-80, KAN-92) as before. That lock stays the only GPU serialisation, so
  CLI runs next to the server are covered as well.
* Cancel: a queued job ends at once; a running stage gets SIGINT (the runner writes its
  manifest and releases the GPU lock, COLMAP/worker containers end via their watchdog) and
  SIGKILL after ``server.cancel_grace_s``.
* Resume: failed, cancelled and interrupted jobs are queued again and continue with the
  first unfinished stage. Jobs still ``running`` when the server starts were cut off by a
  crash and become ``interrupted``.
* Uploads during a job (KAN-90): a complete upload into a scan with a waiting or running job
  is marked pending and added as a flight once no job of the scan is active (worker loop,
  i.e. right after a job ends, and at server start). Jobs of a scan are not submitted while a
  flight import into it runs, so a job always sees a stable flight list.
* Exit 30 (OOM): one retry of the stage with ``server.oom_retry_profile`` of the job's
  profile; the remaining stages then use that profile too.

Stage output goes to ``<scan>/jobs/<job_id>.log``; progress and manifest results are
stored as events (`dronescan.server.store`).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Literal

import structlog

from dronescan.capture.scan import SCAN_FILE, ScanError, scan_lock
from dronescan.common import error_catalog as catalog
from dronescan.common.config import (
    ProfileError,
    ServerSettings,
    Settings,
    StageEta,
    load_settings,
)
from dronescan.common.gpu import gpu_name
from dronescan.common.progress import progress_file, read_progress, started_marker
from dronescan.common.stage import MANIFEST_NAME, ExitCode, Manifest, load_manifest
from dronescan.server.cleanup import CleanupArea, finish_cleanup, move_intermediates
from dronescan.server.eta import StageTracker, estimate_stages, scan_features, stage_model
from dronescan.server.procs import process_start_ticks, stop_stage_group
from dronescan.server.published import publish
from dronescan.server.scans import move_to_trash, remove_flight
from dronescan.server.store import Job, JobEvent, JobStatus, JobStore, StageStatus, new_job_id
from dronescan.server.uploads import PartialUpload, add_pending, pending_uploads

JOBS_DIR = "jobs"
SERVER_LOCK = ".server.lock"
"""Held by the running server (one per workspace); `scan clean` refuses while it is held."""
StageName = Literal["ingest", "sfm", "recon", "compress"]
PIPELINE: tuple[StageName, ...] = ("ingest", "sfm", "recon", "compress")
"""Stage commands in pipeline order (search index follows with EP-07)."""

StageCommand = Callable[[str, Path, str | None, bool], list[str]]
ACCEPT_QUALITY_STAGES = ("ingest",)
"""Stages with ``--accept-quality`` (KAN-99): a job with ``accept_quality`` passes it on."""

log = structlog.get_logger(__name__)


class JobStateError(Exception):
    """The job is in a state that does not allow the operation; ``code`` names the reason."""

    def __init__(self, code: str) -> None:
        super().__init__(catalog.cause(code))
        self.code = code


def stage_command(stage: str, scan_dir: Path, profile: str | None, force: bool) -> list[str]:
    """``drone-scan <stage>`` with the interpreter of the server (same environment)."""
    command = [sys.executable, "-m", "dronescan", stage, "--scan", str(scan_dir)]
    if profile is not None:
        command += ["--profile", profile]
    return command + (["--force"] if force else [])


def _percent(done: int, total: int) -> float:
    return round(100.0 * done / total, 1) if total else 100.0


class JobQueue:
    """Single worker thread over a `JobStore`; all public methods are thread-safe."""

    def __init__(
        self,
        store: JobStore,
        workspace: Path,
        settings: ServerSettings,
        command: StageCommand = stage_command,
        stage_marker: str = "dronescan",
        gpu: Callable[[int], str | None] | None = None,
    ) -> None:
        self.store = store
        self.workspace = workspace
        self.settings = settings
        self.command = command
        self.stage_marker = stage_marker  # command-line text of a verifiable stage process
        self.gpu = gpu  # GPU model name per nvidia-smi index (remaining time, KAN-93)
        self._gpus: dict[int, str | None] = {}  # worker thread only
        self._lock = threading.Lock()  # guards the fields below and every job state change
        self._imports_done = threading.Condition(self._lock)
        self._importing: Counter[str] = Counter()  # running flight imports per scan
        self._sweep = threading.Lock()  # one pass over pending uploads at a time
        self._import_threads: list[threading.Thread] = []  # started on cancel; joined by stop
        self._wake = threading.Event()
        self._stopping = False
        self._cancelled: set[str] = set()
        self._running: tuple[str, subprocess.Popen[bytes]] | None = None
        self._thread: threading.Thread | None = None
        self._lock_file: IO[bytes] | None = None

    # --- lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        self._lock_workspace()
        self._interrupt_leftovers()
        self._thread = threading.Thread(target=self._loop, name="job-queue", daemon=True)
        self._thread.start()

    def _lock_workspace(self) -> None:
        """One server per workspace: a second one would stop the stages of the first."""
        self.workspace.mkdir(parents=True, exist_ok=True)
        handle = (self.workspace / SERVER_LOCK).open("ab")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise JobStateError("server.workspace_locked") from None
        self._lock_file = handle  # released with the process or in stop()

    def stop(self) -> None:
        """Stop the worker; a running stage is interrupted and its job becomes resumable."""
        with self._lock:
            self._stopping = True
            running = self._running
        self._wake.set()
        if running is not None:
            self._signal(running[1], signal.SIGINT)
        if self._thread is not None:
            self._thread.join()
        for thread in self._import_threads:  # a half-added flight must not outlive the lock
            thread.join()
        if self._lock_file is not None:
            self._lock_file.close()
            self._lock_file = None

    def _interrupt_leftovers(self) -> None:
        """Jobs still ``running`` were cut off by a crash; their stage process may live on."""
        for job in self.store.jobs(status="running"):
            if job.stage_pgid is not None and job.stage_started is not None:
                log.info("orphan_stage_check", job_id=job.id, grace_s=self.settings.cancel_grace_s)
                stopped = stop_stage_group(
                    job.stage_pgid,
                    job.stage_started,
                    self.stage_marker,
                    self.settings.cancel_grace_s,
                )
                if stopped:
                    log.warning("orphan_stage_stopped", job_id=job.id)
                    job.warnings.append(
                        f"Stufe {job.current_stage}: der Prozess lief nach einem Serverabsturz "
                        "weiter und wurde beendet."
                    )
            job.stage_pgid = job.stage_started = None
            self._interrupted(job)

    # --- API operations ----------------------------------------------------------------
    def active_job(self, scan_id: str) -> Job | None:
        """The queued or running job of ``scan_id``, if any."""
        return next(
            (j for j in self.store.jobs(scan_id) if j.status in ("queued", "running")), None
        )

    def submit(
        self,
        scan_id: str,
        stages: list[str],
        profile: str | None,
        force: bool,
        accept_quality: bool = False,
        preview: bool = False,
    ) -> Job:
        with self._lock:
            self._wait_for_imports(scan_id)
            if not (self.workspace / scan_id / SCAN_FILE).is_file():  # deleted meanwhile
                raise JobStateError("server.scan_not_found")
            if any(j.status in ("queued", "running") for j in self.store.jobs(scan_id)):
                raise JobStateError("server.job_conflict")
            job = Job(
                id=new_job_id(),
                scan_id=scan_id,
                stages=stages,
                profile=profile,
                preview=preview,
                force=force,
                accept_quality=accept_quality,
            )
            self.store.add(job, _job_event(job))
        self._wake.set()
        log.info(
            "job_queued",
            job_id=job.id,
            stages=stages,
            accept_quality=accept_quality,
            preview=preview,
        )
        return job

    def delete_scan(self, scan_id: str) -> Path:
        """Take ``scan_id`` out of the workspace and drop its job history (KAN-55).

        The directory is renamed under the lock (no job can be submitted for it afterwards) and
        returned; the caller removes it. Refused while a job of the scan waits or runs.
        """
        with self._lock:
            self._wait_for_imports(scan_id)
            if self.active_job(scan_id) is not None:
                raise JobStateError("server.job_conflict")
            # The scan lock waits for a running flight import (upload) and edits of info.yaml.
            with scan_lock(self.workspace / scan_id):
                trash = move_to_trash(self.workspace, scan_id)
            self.store.delete_jobs(scan_id)
        log.info("scan_deleted")  # no id: ids are slugs of names
        return trash

    def remove_flight(self, scan_id: str, flight_id: str) -> list[Path]:
        """Remove one flight from ``scan_id`` (KAN-83); returns the renamed leftovers to delete.

        Refused while a job of the scan waits or runs (the job reads the flight list); a running
        upload into the scan is waited for by the scan lock. ``FlightNotFoundError``/``ScanError``
        come from ``scans.remove_flight``.
        """
        with self._lock:
            self._wait_for_imports(scan_id)
            if self.active_job(scan_id) is not None:
                raise JobStateError("server.job_conflict")
            trash = remove_flight(self.workspace / scan_id, flight_id)
        log.info("flight_removed", flight=flight_id)
        return trash

    def clean_scan(self, scan_id: str) -> dict[CleanupArea, list[Path]]:
        """Move the intermediate results of ``scan_id`` aside (KAN-64); returns the renamed
        entries for `finish_cleanup` (the caller removes them without a lock).

        Refused while a job of the scan waits or runs (it reads and writes those files); a
        running upload into the scan is waited for by the scan lock.
        """
        with self._lock:
            self._wait_for_imports(scan_id)
            if self.active_job(scan_id) is not None:
                raise JobStateError("server.job_conflict")
            return move_intermediates(self.workspace / scan_id)

    def cancel(self, job_id: str) -> Job:
        """Cancel ``job_id``; a running job is returned still running and ends asynchronously
        (final state via SSE or GET)."""
        with self._lock:
            job = self._get(job_id)
            if job.status == "queued":
                cause = catalog.cause("common.interrupted")
                cancelled = self._finish(job, "cancelled", error=cause)
                # uploads that waited for this job: the worker may be busy with another scan
                thread = threading.Thread(
                    target=self._import_pending_safely, name="pending-imports", daemon=True
                )
                self._import_threads = [t for t in self._import_threads if t.is_alive()]
                self._import_threads.append(thread)
                thread.start()
                return cancelled
            if job.status != "running":
                raise JobStateError("server.job_not_cancellable")
            self._cancelled.add(job_id)
            running = self._running
        if running is not None and running[0] == job_id:
            self._signal(running[1], signal.SIGINT)
        log.info("job_cancel_requested", job_id=job_id)
        return job

    def resume(self, job_id: str) -> Job:
        with self._lock:
            job = self._get(job_id)
            if job.status not in ("failed", "cancelled", "interrupted"):
                raise JobStateError("server.job_not_resumable")
            self._wait_for_imports(job.scan_id)
            if any(
                j.status in ("queued", "running") and j.id != job_id
                for j in self.store.jobs(job.scan_id)
            ):
                raise JobStateError("server.job_conflict")
            self._cancelled.discard(job_id)
            # A cleanup since then (KAN-64) removed what the finished stages produced: start
            # over; the stages that kept their results come from the cache.
            restart = self._cleaned_since(job)
            job = job.model_copy(
                update={
                    **({"stages_done": 0, "progress": 0.0} if restart else {}),
                    "status": "queued",
                    "exit_code": None,
                    "error": None,
                    "error_code": None,
                    "hints": [],
                    "finished": None,
                }
            )
            self.store.save(job, _job_event(job))
        self._wake.set()
        log.info("job_resumed", job_id=job_id, stages_done=job.stages_done)
        return job

    def _cleaned_since(self, job: Job) -> bool:
        """True if a stage the job already finished lost its intermediate results (KAN-64)."""
        scan_dir = self.workspace / job.scan_id
        for stage in job.stages[: job.stages_done]:
            manifest = load_manifest(scan_dir / stage / MANIFEST_NAME)
            if manifest is not None and manifest.cleaned is not None:
                return True
        return False

    # --- flight imports (KAN-90) -------------------------------------------------------
    def import_or_defer(self, scan_id: str, defer: Callable[[], None]) -> bool:
        """Decide for a complete upload: True means no job of ``scan_id`` waits or runs and the
        caller adds the flight now, then calls `end_import`. Otherwise ``defer`` runs under the
        lock (marks the upload pending) and the worker adds it after the job."""
        with self._lock:
            if self.active_job(scan_id) is not None:
                defer()
                return False
            self._importing[scan_id] += 1
            return True

    def end_import(self, scan_id: str) -> None:
        with self._lock:
            self._importing[scan_id] -= 1
            if self._importing[scan_id] <= 0:
                del self._importing[scan_id]
            self._imports_done.notify_all()

    def discard_upload(self, scan_id: str, part: PartialUpload) -> bool:
        """DELETE of an upload: waits while a flight is being added to the scan, so a pending
        upload is either discarded or already a flight, never both. False: unknown upload."""
        with self._lock:
            self._wait_for_imports(scan_id)
            if part.status() is None:
                return False
            part.forget()
        return True

    def _wait_for_imports(self, scan_id: str) -> None:
        """Caller holds ``self._lock``: a job must not start while a flight is being added."""
        while self._importing[scan_id] > 0:
            self._imports_done.wait()

    def _import_pending_safely(self) -> None:
        try:
            self.import_pending()
        except Exception as exc:  # a thread must not die with a traceback containing paths
            log.error("pending_import_crashed", error_type=type(exc).__name__)

    def import_pending(self) -> int:
        """Add pending uploads of scans without a waiting or running job; returns the count.

        A job submitted in the moment between the end of the previous job and this pass runs
        without the upload (it still sees a stable flight list); the upload follows after it.
        """
        added = 0
        with self._sweep:
            for scan_dir, part in pending_uploads(self.workspace):
                scan_id = scan_dir.name
                with self._lock:
                    if self._stopping or self.active_job(scan_id) is not None:
                        continue
                    self._importing[scan_id] += 1
                try:
                    if part.pending() and add_pending(scan_dir, part) is not None:
                        added += 1
                finally:
                    self.end_import(scan_id)
        return added

    def _get(self, job_id: str) -> Job:
        job = self.store.get(job_id)
        if job is None:
            raise JobStateError("server.job_not_found")
        return job

    # --- worker ------------------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            self._import_pending_safely()  # right after a job ended, before the next one starts
            with self._lock:
                if self._stopping:
                    return
                job = self.store.claim_next()
                if job is not None:
                    self.store.save(job, _job_event(job))
            if job is None:
                self._wake.wait(self.settings.queue_poll_s)
                self._wake.clear()
                continue
            try:
                self._run(job)
            except Exception as exc:  # the worker must survive any single job
                # Only the type: messages and tracebacks may contain paths with names.
                log.error("job_crashed", job_id=job.id, error_type=type(exc).__name__)
                code = "common.unexpected"
                with self._lock:
                    current = self._get(job.id)
                    self._finish(current, "failed", catalog.cause(code), code, catalog.hints(code))

    def _run(self, job: Job) -> None:
        scan_dir = self.workspace / job.scan_id
        log_path = scan_dir / JOBS_DIR / f"{job.id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log.info("job_started", job_id=job.id, stages_done=job.stages_done)
        while job.stages_done < len(job.stages):
            index = job.stages_done
            stage = job.current_stage = job.stages[index]
            tracker = self._tracker(job, index)
            started = datetime.now(UTC)
            remaining = tracker.remaining(None, tracker.started)
            tracker.sent(remaining, tracker.started)
            self._stage_event(job, index, None, "running", remaining, started=started)
            code, manifest, skipped = self._run_stage(
                job, index, scan_dir, log_path, tracker, started
            )
            with self._lock:
                stopping, cancelled = self._stopping, job.id in self._cancelled
                self._cancelled.discard(job.id)
            if cancelled or stopping:
                self._stage_event(job, index, manifest, "error")
                if cancelled:
                    self._finish(job, "cancelled", error=catalog.cause("common.interrupted"))
                else:
                    self._interrupted(job)
                return
            retry = self._retry_profile(job) if code == ExitCode.OOM else None
            if retry is not None:
                job.warnings.append(
                    f"Stufe {stage}: zu wenig Speicher, Wiederholung mit Profil {retry}."
                )
                self._stage_event(job, index, manifest, "oom")
                job.profile, job.oom_retried = retry, True
                continue
            if code != ExitCode.OK:
                self._stage_event(job, index, manifest, None)
                self._fail(job, code, manifest)
                return
            job.stages_done += 1
            job.progress = _percent(job.stages_done, len(job.stages))
            if manifest is not None:
                job.warnings.extend(manifest.warnings)
            self._stage_event(job, index, manifest, "skipped" if skipped else "ok")
        job.current_stage = None
        try:
            publish(scan_dir)  # switch the walkthrough to the new model only now (KAN-91)
        except OSError:
            failed = "server.publish_failed"
            self._finish(job, "failed", catalog.cause(failed), failed, catalog.hints(failed))
            return
        if self.settings.cleanup_after_job:
            self._clean_after(job, scan_dir)
        self._finish(job, "succeeded")

    def _clean_after(self, job: Job, scan_dir: Path) -> None:
        """Automatic cleanup after a successful job (``server.cleanup_after_job``, KAN-64). The
        job still counts as running, so no other job, cleanup or flight import touches the scan.
        A failure only warns: the model is computed and published."""
        try:
            finish_cleanup(scan_dir, move_intermediates(scan_dir))
        except (OSError, ScanError):
            job.warnings.append(catalog.cause("server.cleanup_failed"))
            log.warning("scan_cleanup_failed")

    def _run_stage(
        self,
        job: Job,
        index: int,
        scan_dir: Path,
        log_path: Path,
        tracker: StageTracker,
        started: datetime,
    ) -> tuple[int, Manifest | None, bool]:
        """Run one stage process; returns exit code, its manifest and whether it was cached."""
        stage = job.stages[index]
        manifest_path = scan_dir / stage / MANIFEST_NAME
        before = load_manifest(manifest_path)
        progress = progress_file(scan_dir / stage)
        with contextlib.suppress(OSError):  # left over from an interrupted run
            for old in (progress, started_marker(scan_dir / stage)):
                old.unlink(missing_ok=True)
        command = self.command(stage, scan_dir, job.profile, job.force)
        if job.accept_quality and stage in ACCEPT_QUALITY_STAGES:
            command = [*command, "--accept-quality"]
        with log_path.open("ab") as output:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # own process group: SIGINT reaches the whole stage
            )
            job.stage_pgid, job.stage_started = proc.pid, process_start_ticks(proc.pid)
            self.store.save(job)  # after a hard kill of the server the next start finds the stage
            with self._lock:
                self._running = (job.id, proc)
                interrupt = self._stopping or job.id in self._cancelled
            if interrupt:  # cancelled between claiming the job and starting the process
                self._signal(proc, signal.SIGINT)
            try:
                code = self._wait(proc, job, index, progress, tracker, started)
            finally:
                with self._lock:
                    self._running = None
                job.stage_pgid = job.stage_started = None
                with contextlib.suppress(OSError):
                    for done in (progress, started_marker(scan_dir / stage)):
                        done.unlink(missing_ok=True)
        manifest = load_manifest(manifest_path)
        skipped = (
            code == 0
            and before is not None
            and manifest is not None
            and before.finished == manifest.finished
        )
        return code, manifest, skipped

    def _wait(
        self,
        proc: subprocess.Popen[bytes],
        job: Job,
        index: int,
        progress: Path,
        tracker: StageTracker,
        started: datetime,
    ) -> int:
        """Wait for the stage; meanwhile send updated remaining times from its progress file.

        Runs without ``self._lock``: reading the file must not block cancel or uploads. Only
        ``proc.wait`` ends the loop: a failing update must not lose track of the stage process.
        """
        marker = started_marker(progress.parent.parent)
        waiting = True  # a GPU stage may wait for the GPU lock first (marker ends that)
        while True:
            try:
                return proc.wait(self.settings.progress_poll_s)
            except subprocess.TimeoutExpired:
                pass
            try:
                state = read_progress(progress)
                now = time.monotonic()
                if waiting and marker.exists():
                    since = max(0.0, time.time() - marker.stat().st_mtime)
                    waiting, started = False, datetime.now(UTC) - timedelta(seconds=since)
                    tracker.restart(now - since)
                remaining = tracker.remaining(state, now)
                if tracker.due(remaining, now):
                    tracker.sent(remaining, now)
                    fraction = tracker.fraction(state)
                    percent = None if fraction is None else round(100 * fraction, 1)
                    self._stage_event(job, index, None, "running", remaining, percent, started)
            except Exception as exc:  # only the type: messages may contain paths
                log.warning("progress_update_failed", job_id=job.id, error_type=type(exc).__name__)

    def _signal(self, proc: subprocess.Popen[bytes], sig: signal.Signals) -> None:
        """Send ``sig`` to the stage's process group; escalate to SIGKILL after the grace time."""
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return

        def kill_late() -> None:
            try:
                proc.wait(timeout=self.settings.cancel_grace_s)
            except subprocess.TimeoutExpired:
                log.warning("stage_killed", pid=proc.pid)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)

        threading.Thread(target=kill_late, name="stage-kill", daemon=True).start()

    def _tracker(self, job: Job, index: int) -> StageTracker:
        """Remaining time of ``job`` from stage ``index`` on (KAN-53, KAN-93), with the
        settings of the job's profile (None: the default profile, as the stage process)."""
        estimates: list[float | None] = [None] * len(job.stages)
        settings: Settings | None = None
        model: StageEta | None = None
        with contextlib.suppress(ProfileError, ValueError):
            settings = load_settings(job.profile)
        if settings is not None:
            device = settings.gpu_device
            if device not in self._gpus:
                self._gpus[device] = (self.gpu or gpu_name)(device)
            model = settings.server.eta.get(job.stages[index])
            with contextlib.suppress(OSError):  # workspace not readable: no remaining time
                values = scan_features(self.workspace, job.scan_id, settings)
                if values is not None:
                    estimates = estimate_stages(
                        self.workspace,
                        job.scan_id,
                        job.stages,
                        settings,
                        self._gpus[device],
                        values,
                    )
                    model = stage_model(job.stages[index], values, settings)  # KAN-103
        server = settings.server if settings is not None else self.settings
        return StageTracker.for_stage(estimates, index, model, server, time.monotonic())

    def _retry_profile(self, job: Job) -> str | None:
        if job.oom_retried:
            return None
        try:
            retry = load_settings(job.profile).server.oom_retry_profile
        except (ProfileError, ValueError):
            return None
        return retry if retry != job.profile else None

    # --- state changes -----------------------------------------------------------------
    def _fail(self, job: Job, code: int, manifest: Manifest | None) -> None:
        job.exit_code = code
        if manifest is None or manifest.status == "ok":  # process died before its manifest
            crashed = "server.stage_crashed"
            self._finish(job, "failed", catalog.cause(crashed), crashed, catalog.hints(crashed))
            return
        self._finish(job, "failed", manifest.error, manifest.error_code, list(manifest.hints))

    def _finish(
        self,
        job: Job,
        status: JobStatus,
        error: str | None = None,
        code: str | None = None,
        hints: list[str] | None = None,
    ) -> Job:
        """Final state of ``job`` plus its event (caller holds no lock or ``self._lock``)."""
        self._cancelled.discard(job.id)  # a late cancel must not hit a later resume
        job.status, job.finished = status, datetime.now(UTC)
        job.error, job.error_code, job.hints = error, code, list(hints or [])
        self.store.save(job, _job_event(job))
        log.info("job_finished", job_id=job.id, status=status, error_code=code)
        return job

    def _interrupted(self, job: Job) -> None:
        code = "server.job_interrupted"
        self._finish(job, "interrupted", catalog.cause(code), code, catalog.hints(code))

    def _stage_event(
        self,
        job: Job,
        index: int,
        manifest: Manifest | None,
        status: StageStatus | None,
        remaining: float | None = None,
        percent: float | None = None,
        started: datetime | None = None,
    ) -> None:
        """Save ``job`` with a stage event; ``status`` None: the manifest's status."""
        event = JobEvent(
            job_id=job.id,
            type="stage",
            status=job.status,
            stage=job.stages[index],
            stage_status=status or (manifest.status if manifest else "error"),
            stage_index=index,
            stage_count=len(job.stages),
            percent=job.progress,
            remaining_s=remaining,
            stage_percent=percent,
            stage_started=started,
        )
        if manifest is not None:
            event.warnings, event.hints = list(manifest.warnings), list(manifest.hints)
            event.error, event.error_code = manifest.error, manifest.error_code
        self.store.save(job, event)


def _job_event(job: Job) -> JobEvent:
    return JobEvent(
        job_id=job.id,
        type="job",
        status=job.status,
        stage=job.current_stage,
        stage_count=len(job.stages),
        percent=job.progress,
        warnings=list(job.warnings),
        hints=list(job.hints),
        error=job.error,
        error_code=job.error_code,
    )
