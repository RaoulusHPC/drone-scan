# SPDX-License-Identifier: AGPL-3.0-or-later
"""Progress of stage ``sfm`` from COLMAP's log lines (KAN-93).

Phases ``extract`` (features per keyframe), ``match`` (image blocks or images of the matcher)
and ``map`` (registered keyframes, summed over the models COLMAP builds one after another).
The counters come from COLMAP 4.2.1's log format; unknown lines are ignored, so another version
only loses the progress within a phase, never the stage. Only counts are written.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from dronescan.common.progress import write_progress

EXTRACT, MATCH, MAP = "extract", "match", "map"
_EXTRACTED = re.compile(r"Processed file \[(\d+)/(\d+)\]")
_MATCH_BLOCK = re.compile(r"Processing block \[(\d+)/(\d+), (\d+)/(\d+)\]")  # exhaustive
_MATCH_IMAGE = re.compile(r"Processing image \[(\d+)/(\d+)\]")  # sequential
_MATCH_PAIRS = re.compile(r"Processing block \[(\d+)/(\d+)\]")  # pair list (KAN-38)
_WINDOW_STEPS = 1000  # resolution when two matchers share the phase
_REGISTERED = re.compile(r"Registering image #\d+ \(num_reg_frames=(\d+)\)")


class SfmProgress:
    """Writes the progress file of ``sfm``; one callback per COLMAP command."""

    def __init__(self, path: Path, keyframes: int) -> None:
        self._path = path
        self._keyframes = max(1, keyframes)
        self._state: tuple[str, int, int] | None = None

    def _set(self, phase: str, done: int, total: int) -> None:
        """Write on every change: COLMAP logs a few counter lines per second at most."""
        state = (phase, min(done, total), total)
        if state != self._state:
            self._state = state
            write_progress(self._path, *state)

    def start(self, phase: str) -> None:
        self._set(phase, 0, self._keyframes)

    def extractor(self, offset: int) -> Callable[[str], None]:
        """Lines of one feature_extractor call; ``offset``: keyframes of earlier calls."""

        def on_line(line: str) -> None:
            if match := _EXTRACTED.search(line):
                self._set(EXTRACT, offset + int(match[1]), self._keyframes)

        return on_line

    def matcher(self, window: tuple[float, float] | None = None) -> Callable[[str], None]:
        """Lines of one matcher call.

        ``window``: share of the phase (start, end) when sequential matching and the pairs
        between flights (KAN-38) follow each other, so the phase never runs backwards.
        """

        def report(done: int, total: int) -> None:
            if window is None:
                self._set(MATCH, done, total)
            else:
                start, end = window
                share = start + (end - start) * min(done, total) / total
                self._set(MATCH, round(share * _WINDOW_STEPS), _WINDOW_STEPS)

        def on_line(line: str) -> None:
            if block := _MATCH_BLOCK.search(line):
                row, rows, column, columns = (int(value) for value in block.groups())
                report((row - 1) * columns + column, max(1, rows * columns))
            elif image := _MATCH_IMAGE.search(line):
                report(int(image[1]), max(1, int(image[2])))
            elif pairs := _MATCH_PAIRS.search(line):
                report(int(pairs[1]), max(1, int(pairs[2])))

        return on_line

    def mapper(self) -> Callable[[str], None]:
        earlier = 0  # registered keyframes of the finished models
        current = 0

        def on_line(line: str) -> None:
            nonlocal earlier, current
            if match := _REGISTERED.search(line):
                count = int(match[1])
                if count < current:  # COLMAP started the next model
                    earlier += current
                current = count
                self._set(MAP, earlier + current, self._keyframes)

        return on_line
