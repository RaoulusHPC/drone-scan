# SPDX-License-Identifier: AGPL-3.0-or-later
"""Progress files of long stages (KAN-93).

AC: long stages report real progress (recon: training iterations, sfm: registered images and
matching steps as far as COLMAP reports them); progress messages hold no image or path content.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from dronescan.common import gpu
from dronescan.common.progress import (
    StageProgress,
    progress_file,
    read_progress,
    write_progress,
)
from dronescan.sfm.colmap import _LogFollower
from dronescan.sfm.progress import EXTRACT, MAP, MATCH, SfmProgress


def test_progress_file_holds_only_phase_and_counts(tmp_path: Path) -> None:
    """Given a stage writing its progress (AC 5),
    Then the file contains exactly phase, done and total: no paths, no image content."""
    path = progress_file(tmp_path / "recon")
    write_progress(path, "train", 300, 15000)
    assert json.loads(path.read_text()) == {"phase": "train", "done": 300, "total": 15000}
    assert read_progress(path) == StageProgress(phase="train", done=300, total=15000)
    assert path == tmp_path / "recon" / "progress" / "progress.json"


def test_invalid_phase_names_are_not_written(tmp_path: Path) -> None:
    """A phase name is a fixed word, never free text such as a file name."""
    path = progress_file(tmp_path / "sfm")
    write_progress(path, "/home/anna/wohnung.mp4", 1, 2)
    assert not path.exists()


def test_reading_tolerates_missing_and_broken_files(tmp_path: Path) -> None:
    path = progress_file(tmp_path / "recon")
    assert read_progress(path) is None
    path.parent.mkdir(parents=True)
    path.write_text("{kaputt")
    assert read_progress(path) is None
    path.write_text(json.dumps({"phase": "train", "done": 1, "total": 2, "path": "/x"}))
    assert read_progress(path) is None  # unknown fields are refused


def test_writing_into_a_missing_or_readonly_place_does_not_fail(tmp_path: Path) -> None:
    """Progress is a display: a write error must not end the stage."""
    blocked = tmp_path / "datei"
    blocked.write_text("")
    write_progress(blocked / "progress" / "progress.json", "train", 1, 2)  # parent is a file


def test_fraction_is_capped() -> None:
    assert StageProgress(phase="map", done=12, total=10).fraction == 1.0


# --- sfm: COLMAP 4.2.1 log lines ------------------------------------------------------------
def read(path: Path) -> tuple[str, int, int]:
    progress = read_progress(path)
    assert progress is not None
    return progress.phase, progress.done, progress.total


def test_sfm_counts_extracted_keyframes_over_several_camera_groups(tmp_path: Path) -> None:
    """Given two feature_extractor calls (two camera setups with 3 and 2 keyframes),
    Then the extract phase counts across both calls."""
    path = tmp_path / "progress.json"
    progress = SfmProgress(path, keyframes=5)
    progress.start(EXTRACT)
    assert read(path) == (EXTRACT, 0, 5)
    first = progress.extractor(0)
    first("I20261206 10:00:01.000 feature_extraction.cc:250] Processed file [2/3]")
    assert read(path) == (EXTRACT, 2, 5)
    progress.extractor(3)("Processed file [1/2]")
    assert read(path) == (EXTRACT, 4, 5)


def test_sfm_counts_matching_blocks_and_sequential_images(tmp_path: Path) -> None:
    path = tmp_path / "progress.json"
    progress = SfmProgress(path, keyframes=200)
    on_line = progress.matcher()
    on_line("I20261206 pairing.cc:100] Processing block [2/3, 1/3]")
    assert read(path) == (MATCH, 4, 9)
    on_line("Processing image [30/200]")
    assert read(path) == (MATCH, 30, 200)
    on_line("Elapsed time: 0.1 [minutes]")  # other lines do not change anything
    assert read(path) == (MATCH, 30, 200)


def test_sfm_matchers_share_the_match_phase_without_running_backwards(tmp_path: Path) -> None:
    """Given sequential matching followed by the pairs between flights (KAN-38),
    Then each matcher fills its share of the phase, so the phase only grows."""
    path = tmp_path / "progress.json"
    progress = SfmProgress(path, keyframes=200)
    progress.matcher((0.0, 0.8))("Processing image [100/200]")
    assert read(path) == (MATCH, 400, 1000)
    progress.matcher((0.8, 1.0))("I20261207 pairing.cc:10] Processing block [1/4]")
    assert read(path) == (MATCH, 850, 1000)


def test_sfm_sums_registered_keyframes_over_the_models(tmp_path: Path) -> None:
    """Given COLMAP building a second model after the first one (counter starts again),
    Then the map phase counts the keyframes of both models."""
    path = tmp_path / "progress.json"
    progress = SfmProgress(path, keyframes=10)
    on_line = progress.mapper()
    for count in (2, 3, 6):
        on_line(f"Registering image #{count + 10} (num_reg_frames={count})")
    assert read(path) == (MAP, 6, 10)
    on_line("Registering image #4 (num_reg_frames=2)")  # next model
    assert read(path) == (MAP, 8, 10)


def test_log_follower_passes_new_lines_while_the_command_runs(tmp_path: Path) -> None:
    """Given a log file that grows while a command runs (COLMAP writes it),
    Then every complete line reaches the callback, also the ones written at the end."""
    log_file = tmp_path / "01_mapper.log"
    log_file.write_text("")
    lines: list[str] = []
    with _LogFollower(log_file, lines.append), log_file.open("a") as handle:
        handle.write("erste Zeile\nzweite ")
        handle.flush()
        time.sleep(1.5)  # one poll of the follower
        handle.write("Zeile\ndritte Zeile\n")
    assert lines == ["erste Zeile", "zweite Zeile", "dritte Zeile"]


def test_log_follower_stops_calling_a_failing_callback(tmp_path: Path) -> None:
    """A broken progress callback must never fail the COLMAP step."""
    log_file = tmp_path / "02.log"
    log_file.write_text("a\nb\n")
    calls: list[str] = []

    def broken(line: str) -> None:
        calls.append(line)
        raise ValueError(line)

    with _LogFollower(log_file, broken):
        pass
    assert calls == ["a"]


# --- GPU name for the estimate ----------------------------------------------------------------
def test_gpu_name_by_nvidia_smi_index(monkeypatch: pytest.MonkeyPatch) -> None:
    output = "0, NVIDIA GeForce GTX 1060 6GB\n1, NVIDIA GeForce RTX 2070 SUPER\n"

    def fake_run(command: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        assert command[0] == "nvidia-smi"
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr("dronescan.common.gpu.subprocess.run", fake_run)
    assert gpu.gpu_name(1) == "NVIDIA GeForce RTX 2070 SUPER"
    assert gpu.gpu_name(5) is None


def test_gpu_name_without_nvidia_smi(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(command: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(command[0])

    monkeypatch.setattr("dronescan.common.gpu.subprocess.run", missing)
    assert gpu.gpu_name(0) is None


def test_progress_writes_are_atomic_for_a_concurrent_reader(tmp_path: Path) -> None:
    """The queue reads while the stage writes: it sees an old or a new state, never a torn one."""
    path = progress_file(tmp_path / "recon")
    write_progress(path, "train", 0, 1000)
    stop = threading.Event()
    seen: list[StageProgress | None] = []

    def reader() -> None:
        while not stop.is_set():
            seen.append(read_progress(path))

    thread = threading.Thread(target=reader)
    thread.start()
    for done in range(0, 1000, 10):
        write_progress(path, "train", done, 1000)
    stop.set()
    thread.join()
    assert seen and all(state is not None for state in seen)
