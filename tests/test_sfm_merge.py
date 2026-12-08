# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage `sfm`: several flights in one model (KAN-38).

AC1: flights are registered together; areas they share connect them (pairs between flights in
addition to sequential matching). AC2: flights that cannot be connected get a hint for a bridge
flight through the doorway where they come closest. AC3 (3 flights of one recording): GPU tests
at the end of this file.

CPU only: the fake docker of `tests/test_sfm.py` leaves a real COLMAP database.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

from dronescan.common.config import load_settings
from dronescan.common.smoke import _cli
from dronescan.common.stage import MANIFEST_NAME, ExitCode, load_manifest
from dronescan.sfm.diagnosis import find_bridge
from dronescan.sfm.merge import merge_pair_count, merge_pairs, pair_list
from tests.synthetic_room import View, aligned_position_errors, views, write_jpegs
from tests.test_docker import require_image
from tests.test_sfm import (
    MAX_PROCESS_MIB,
    ROOT,
    SMALL,
    FakeDocker,
    docker,
    make_scan,
    needs_colmap,
    sfm,
    with_sfm,
)
from tests.test_sfm_diagnosis import STRONG, chain, names

__all__ = ["docker"]  # fixture re-exported from test_sfm

SEQUENTIAL = {"exhaustive_max_keyframes": 10}  # every scan below is matched sequentially


# ---------- pairs between flights ----------


def test_pairs_connect_the_edges_of_each_flight_with_the_others() -> None:
    """Given two flights of 10 keyframes, edges of 2 and every 5th keyframe as sample,
    When the pairs are chosen,
    Then edge × edge and edge × sample of the other flight are listed, never two keyframes of
    the same flight, the earlier flight first, in a stable order.
    """
    flights = {"f01": names("f01", 10), "f02": names("f02", 10)}

    pairs = merge_pairs(flights, edge=2, stride=5, max_pairs=1000)

    def number(image: str) -> int:
        return int(Path(image).stem)

    found = {(number(a), number(b)) for a, b in pairs}
    edges, sample = {1, 2, 9, 10}, {1, 6}
    expected = {(a, b) for a in edges for b in edges | sample}
    expected |= {(a, b) for a in sample for b in edges}
    assert found == expected
    assert all(a.startswith("f01/") and b.startswith("f02/") for a, b in pairs)
    assert pairs == sorted(pairs) == merge_pairs(flights, edge=2, stride=5, max_pairs=1000)
    assert pair_list(pairs[:1]) == "f01/frames/000001.jpg f02/frames/000001.jpg\n"


def test_pairs_cover_every_pair_of_flights() -> None:
    """Given three flights, Then each of them is paired with both others (a flight may start
    where any other one ended)."""
    flights = {f: names(f, 6) for f in ("f01", "f02", "f03")}

    pairs = merge_pairs(flights, edge=1, stride=3, max_pairs=1000)

    linked = {(a.split("/")[0], b.split("/")[0]) for a, b in pairs}
    assert linked == {("f01", "f02"), ("f01", "f03"), ("f02", "f03")}


def test_pairs_stay_within_the_budget() -> None:
    """Given flights of 200 keyframes and a small budget,
    When the pairs are chosen,
    Then the sample gets sparser and then the edges shorter until the budget holds, and the
    edges against each other stay in the list.
    """
    flights = {"f01": names("f01", 200), "f02": names("f02", 200)}

    unlimited = merge_pairs(flights, edge=20, stride=5, max_pairs=10**6)
    limited = merge_pairs(flights, edge=20, stride=5, max_pairs=2000)
    tiny = merge_pairs(flights, edge=20, stride=5, max_pairs=10)

    assert len(unlimited) > 2000 >= len(limited) > 1000
    assert ("f01/frames/000200.jpg", "f02/frames/000001.jpg") in limited
    assert 0 < len(tiny) <= 10
    assert ("f01/frames/000200.jpg", "f02/frames/000001.jpg") in tiny


def test_budget_below_the_smallest_setting_cuts_the_list() -> None:
    """Given a budget smaller than one keyframe per edge needs,
    Then the list is cut to the budget instead of switching the pairs off."""
    flights = {f: names(f, 50) for f in ("f01", "f02", "f03")}

    assert len(merge_pairs(flights, edge=20, stride=5, max_pairs=2)) == 2


@pytest.mark.parametrize(
    ("sizes", "max_pairs"),
    [
        ((10, 10), 1000),
        ((200, 200, 200), 20000),
        ((50, 300), 2000),
        ((80, 80, 80), 5),
        ((40,), 100),
    ],
)
def test_pair_count_for_the_remaining_time_is_the_stage_selection(
    sizes: tuple[int, ...], max_pairs: int
) -> None:
    """Given flights of ``sizes`` keyframes, Then the count the remaining time uses (KAN-103)
    equals the number of pairs the stage matches, budget included."""
    flights = {f"f{i:02d}": names(f"f{i:02d}", size) for i, size in enumerate(sizes, 1)}

    count = merge_pair_count(sizes, 20, 5, max_pairs)

    assert count == len(merge_pairs(flights, edge=20, stride=5, max_pairs=max_pairs))


def test_no_pairs_for_one_flight_or_without_budget() -> None:
    flights = {"f01": names("f01", 10)}
    assert merge_pairs(flights, edge=2, stride=5, max_pairs=1000) == []
    two = {"f01": names("f01", 10), "f02": names("f02", 10)}
    assert merge_pairs(two, edge=2, stride=5, max_pairs=0) == []


def test_profiles_have_the_merge_values() -> None:
    for profile in ("low_vram_6gb", "default_8gb", "preview_6gb", "preview_8gb"):
        cfg = load_settings(profile).sfm
        assert (cfg.merge_edge_keyframes, cfg.merge_stride, cfg.merge_max_pairs) == (20, 5, 20000)


# ---------- AC1: matching between flights in the stage ----------


def test_flights_are_matched_against_each_other_after_sequential_matching(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given three flights matched sequentially,
    When the stage runs,
    Then the pairs between flights are matched after the sequential matcher, on the GPU with
    the same match capacity (same VRAM), and their number and time are in the manifest.
    """
    scan_dir = make_scan(tmp_path / "scan", 30, 30, 30)
    docker.models(90)
    settings = with_sfm(**SEQUENTIAL)

    result = sfm(scan_dir, settings)

    assert result.exit_code is ExitCode.OK, result.manifest.error
    commands = docker.commands()
    assert commands.index("sequential_matcher") < commands.index("matches_importer")
    assert commands.index("matches_importer") < commands.index("mapper")
    options = docker.options("matches_importer")
    sequential = docker.options("sequential_matcher")
    assert options["--FeatureMatching.max_num_matches"] == str(settings.sfm.max_num_matches)
    assert options["--FeatureMatching.use_gpu"] == "1"
    assert options["--database_path"] == sequential["--database_path"]
    pair_file = scan_dir / "sfm" / "colmap" / "merge_pairs.txt"
    pairs = pair_file.read_text().splitlines()
    metrics = result.manifest.metrics
    assert metrics["merge_pairs"] == len(pairs) > 0
    assert "merge_matching" in metrics["seconds"]
    gpu_call = [c for c in docker.calls() if "matches_importer" in c][0]
    assert "--gpus" in gpu_call


def test_one_flight_or_exhaustive_matching_needs_no_extra_pairs(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given one flight (sequential) or two flights that are matched exhaustively anyway,
    Then no pairs between flights are matched."""
    one = make_scan(tmp_path / "one", 30)
    docker.models(30)
    assert sfm(one, with_sfm(**SEQUENTIAL)).manifest.metrics["merge_pairs"] == 0
    two = make_scan(tmp_path / "two", 5, 5)
    docker.models(10)
    assert sfm(two).manifest.metrics["merge_pairs"] == 0
    assert "matches_importer" not in docker.commands()


def test_oom_while_matching_between_flights_is_retried(tmp_path: Path, docker: FakeDocker) -> None:
    """Given the GPU runs out of memory while matching between flights,
    Then the whole matching is repeated once with the smaller values, like any other OOM."""
    scan_dir = make_scan(tmp_path / "scan", 20, 20)
    docker.models(40)
    docker.fail("matches_importer", "CUDA error: out of memory")
    settings = with_sfm(**SEQUENTIAL)

    result = sfm(scan_dir, settings)

    assert result.exit_code is ExitCode.OK, result.manifest.error
    assert result.manifest.metrics["oom_retry"] is True
    retry = docker.options("matches_importer", occurrence=1)
    assert retry["--FeatureMatching.max_num_matches"] == str(settings.sfm.oom_retry_num_matches)


def test_pairs_between_flights_connect_flights_that_never_met_in_order(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given three flights where f03 starts where f01 ended (not f02, its neighbour by name),
    When sequential matching finds no pair between them but the pairs between flights do,
    Then the flights form one group and the mapper runs without any warning.
    """
    scan_dir = make_scan(tmp_path / "scan", 30, 30, 30)
    f01, f02, f03 = names("f01", 30), names("f02", 30), names("f03", 30)
    merge = [(f01[-1], f03[0], STRONG), (f03[-1], f02[0], STRONG)]
    docker.database(2000, chain(f01) + chain(f02) + chain(f03), merge=merge)
    docker.models(90)

    result = sfm(scan_dir, with_sfm(**SEQUENTIAL))

    assert result.exit_code is ExitCode.OK, result.manifest.error
    assert result.manifest.metrics["flight_groups"] == [["f01", "f02", "f03"]]
    assert result.manifest.warnings == []


# ---------- AC2: bridge flight ----------


def test_bridge_is_where_the_parts_come_closest() -> None:
    """Given raw matches between keyframes of two separate parts,
    Then the pair with most matches is the place for the bridge flight, with its video times
    on the connected and the separate side."""
    f01, f02 = names("f01", 4), names("f02", 4)
    times = {image: n / 2 for images in (f01, f02) for n, image in enumerate(images, 1)}
    cross = {(f01[1], f02[3]): 9, (f01[2], f02[0]): 4}

    bridge = find_bridge(cross, times, main=f01, other=f02)

    assert bridge is not None
    assert (bridge.main, bridge.other, bridge.matches) == (("f01", 1.0), ("f02", 2.0), 9)


def test_bridge_without_any_pair_follows_the_recording_order() -> None:
    """Given no pair at all between the parts,
    Then the bridge connects the end of the flight before the separate one with its start, or,
    if the separate flight comes first, its end with the start of the next one."""
    f01, f02, f03 = names("f01", 4), names("f02", 4), names("f03", 4)
    times = {image: n / 2 for imgs in (f01, f02, f03) for n, image in enumerate(imgs, 1)}

    later = find_bridge({}, times, main=f01 + f02, other=f03)
    first = find_bridge({}, times, main=f02 + f03, other=f01)

    assert later is not None and first is not None
    assert (later.main, later.other, later.matches) == (("f02", 2.0), ("f03", 0.5), 0)
    assert (first.main, first.other) == (("f02", 0.5), ("f01", 2.0))


def test_bridge_never_starts_in_the_separate_flight() -> None:
    """Given a separate flight that also has some keyframes on the main side (split flight),
    Then the bridge still starts in another flight, and without any other flight there is
    none."""
    f01, f02 = names("f01", 4), names("f02", 4)
    times = {image: n / 2 for images in (f01, f02) for n, image in enumerate(images, 1)}
    cross = {(f02[0], f02[3]): 50, (f01[3], f02[0]): 5}  # a strong pair within f02

    bridge = find_bridge(cross, times, main=f01 + f02[:2], other=f02)

    assert bridge is not None
    assert (bridge.main, bridge.other, bridge.matches) == (("f01", 2.0), ("f02", 0.5), 5)
    assert find_bridge({}, times, main=f02[:2], other=f02) is None


def test_split_flight_is_named_as_mostly_missing(tmp_path: Path, docker: FakeDocker) -> None:
    """Given f02 of which 20 keyframes are in the largest model and 40 in another one,
    When the stage runs,
    Then the warning says that f02 mostly misses, and the bridge starts in f01, never in f02.
    """
    scan_dir = make_scan(tmp_path / "scan", 100, 60)
    f01, f02 = names("f01", 100), names("f02", 60)
    docker.database(2000, chain(f01 + f02))
    docker.models(120, 40)

    result = sfm(scan_dir, with_sfm(**SEQUENTIAL))

    assert result.manifest.metrics["model_flights"] == [{"f01": 100, "f02": 20}, {"f02": 40}]
    assert "Flug f02 hat keine Verbindung zum Rest des Modells und fehlt größtenteils darin." in (
        result.manifest.warnings
    )
    bridge = result.manifest.metrics["bridges"][0]
    assert bridge["flights"] == ["f01", "f02"]


def test_disconnected_flight_gets_a_bridge_hint_with_both_video_times(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given two flights whose best pair (f01 at 0:20, f02 at 0:02) has too few matches,
    When the stage stops before the mapper (`sfm.flights_disconnected`),
    Then after the hint that names the flights comes the bridge flight through that doorway,
    with the video time in both flights; the numbers are in `metrics.bridges`.
    """
    scan_dir = make_scan(tmp_path / "scan", 50, 50)
    f01, f02 = names("f01", 50), names("f02", 50)
    raw = [(f01[39], f02[4], 9), (f01[10], f02[30], 3)]
    docker.database(2000, chain(f01) + chain(f02), raw=raw)

    result = sfm(scan_dir, with_sfm(**SEQUENTIAL))

    assert result.manifest.error_code == "sfm.flights_disconnected"
    hints = result.manifest.hints
    assert hints[0].startswith("Flug f02 hat keinen gemeinsamen Bereich mit Flug f01")
    assert hints[1].startswith(
        "Brückenflug für Flug f02: Am ehesten passen Flug f01 bei 0:20 und Flug f02 bei 0:02 "
        "zusammen (vermutlich dieselbe Tür)."
    )
    assert result.manifest.metrics["bridges"] == [
        {"flights": ["f01", "f02"], "times_s": [20.0, 2.5], "matches": 9}
    ]


def test_flight_in_a_separate_model_is_reported_with_a_bridge(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given three flights connected by one pair, of which the mapper puts the small f03 into
    a model of its own,
    When the largest model still reaches the target (90 %),
    Then the stage succeeds, but a warning says that f03 is missing and a hint names the
    bridge flight at the connecting pair; `metrics.model_flights` lists the flights per model.
    """
    scan_dir = make_scan(tmp_path / "scan", 90, 90, 20)
    f01, f02, f03 = names("f01", 90), names("f02", 90), names("f03", 20)
    pairs = chain(f01 + f02) + chain(f03) + [(f02[-1], f03[0], STRONG)]
    docker.database(2000, pairs)
    docker.models(180, 20)

    result = sfm(scan_dir, with_sfm(exhaustive_max_keyframes=100))

    assert result.exit_code is ExitCode.OK, result.manifest.error
    metrics = result.manifest.metrics
    assert metrics["model_flights"] == [{"f01": 90, "f02": 90}, {"f03": 20}]
    assert result.manifest.warnings == [
        "Flug f03 hat keine Verbindung zum Rest des Modells und fehlt darin."
    ]
    assert result.manifest.hints == [
        "Brückenflug für Flug f03: Am ehesten passen Flug f02 bei 0:45 und Flug f03 bei 0:00 "
        "zusammen (vermutlich dieselbe Tür). Dort einen kurzen weiteren Flug aufnehmen: bei 0:45 "
        "aus Flug f02 beginnen und langsam durch die Tür bis zur Stelle bei 0:00 aus Flug f03 "
        "fliegen, dann zurück. Ihn als weiteren Flug hinzufügen und neu verarbeiten."
    ]
    assert not (scan_dir / "sfm" / "colmap" / "part_1").exists()


def test_failed_scan_names_the_bridge_before_the_general_hints(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given two flights of the same size in two models,
    When the stage fails (50 %),
    Then the first hint is the bridge flight and f02 is not named again as "nur 0 von 50"."""
    scan_dir = make_scan(tmp_path / "scan", 50, 50)
    f01, f02 = names("f01", 50), names("f02", 50)
    docker.database(2000, chain(f01 + f02))
    docker.models(50, 50)

    result = sfm(scan_dir, with_sfm(**SEQUENTIAL))

    assert result.manifest.error_code == "sfm.no_model"
    assert result.manifest.hints[0].startswith("Brückenflug für Flug f02: Am ehesten passen")
    assert not any(hint.startswith("Flug f02") for hint in result.manifest.hints)


# ---------- AC3: three flights of one recording (GPU, GTX 1060) ----------


def flights_scan(scan_dir: Path, parts: dict[str, list[View]]) -> Path:
    """Synthetic room recorded in several flights (same room texture, own keyframe numbers)."""
    require_image("colmap")
    make_scan(scan_dir, *(len(poses) for poses in parts.values()), images=False)
    for flight, poses in parts.items():
        write_jpegs(scan_dir / "ingest" / flight / "frames", poses, SMALL)
    return scan_dir


def flight_errors(scan_dir: Path, parts: dict[str, list[View]]) -> NDArray[np.float64]:
    """Camera position errors (m) of the stored model, all flights together."""
    lines = (scan_dir / "sfm" / "colmap" / "sparse" / "0" / "images.txt").read_text().splitlines()
    estimated, truth = [], []
    for line in [line for line in lines if not line.startswith("#")][0::2]:
        fields = line.split()
        w, x, y, z = (float(v) for v in fields[1:5])
        rotation = np.array(
            [
                [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
            ]
        )
        estimated.append(-rotation.T @ np.array([float(v) for v in fields[5:8]]))
        name = Path(fields[9])
        truth.append(parts[name.parts[0]][int(name.stem) - 1].centre)
    return aligned_position_errors(np.array(estimated), np.array(truth))


def three_flights() -> dict[str, list[View]]:
    """A loop through the room in three flights; f03 fills the gap between f01 and f02, so the
    flights meet where f01 ends and f03 begins, never at their neighbours by name."""
    poses = views(45)
    return {"f01": poses[0:15], "f02": poses[30:45], "f03": poses[15:30]}


# Sequential matching without loop detection (the tree build times out at once): only the
# pairs between flights can connect f03.
NO_LOOP = {"exhaustive_max_keyframes": 10, "sequential_overlap": 4, "loop_vocab_timeout_s": 1}


@pytest.mark.gpu
@needs_colmap
def test_three_flights_become_one_model(tmp_path: Path) -> None:
    """Given a room recorded in three flights that meet out of name order,
    When the stage matches sequentially and between the flights,
    Then all keyframes are in one model, the poses match the ground truth within 2 cm and the
    COLMAP process stays within the VRAM budget.
    """
    parts = three_flights()
    scan_dir = flights_scan(tmp_path / "scan", parts)

    result = sfm(scan_dir, with_sfm(**NO_LOOP))

    assert result.exit_code is ExitCode.OK, (result.manifest.error, result.manifest.hints)
    metrics = result.manifest.metrics
    assert metrics["matcher"] == "sequential"  # really without loop detection
    assert metrics["merge_pairs"] > 0
    assert metrics["registration_ratio"] == 1.0
    assert metrics["flight_groups"] == [["f01", "f02", "f03"]]
    assert flight_errors(scan_dir, parts).max() < 0.02
    assert result.manifest.peak_vram_mb is not None
    assert 0 < result.manifest.peak_vram_mb <= MAX_PROCESS_MIB


@pytest.mark.gpu
@needs_colmap
def test_without_pairs_between_flights_the_scan_splits(tmp_path: Path) -> None:
    """Given the same three flights without the pairs between flights,
    When the stage runs,
    Then f03 is not connected and a hint names a bridge flight to it: the pairs between flights
    are what joins the model above.
    """
    scan_dir = flights_scan(tmp_path / "scan", three_flights())

    result = sfm(scan_dir, with_sfm(**NO_LOOP, merge_max_pairs=0))

    assert result.manifest.metrics["merge_pairs"] == 0
    assert any(hint.startswith("Brückenflug für Flug f03") for hint in result.manifest.hints)


@pytest.mark.gpu
@needs_colmap
def test_sample_clip_in_three_flights_becomes_one_model(tmp_path: Path) -> None:
    """Given data/samples/kurz.mp4 cut into three overlapping parts, added out of order
    (start, end, middle),
    When ingest and sfm run with sequential matching,
    Then at least 90 % of the keyframes of all three flights are in one model.
    """
    require_image("colmap")
    clip = ROOT / "data" / "samples" / "kurz.mp4"
    if clip.stat().st_size < 1024:
        pytest.skip("kurz.mp4 is only an LFS pointer (git lfs pull)")
    workspace = tmp_path / "ws"
    assert _cli("scan", "create", "drei", "--workspace", str(workspace)).returncode == 0
    scan_dir = workspace / "drei"
    for name, start, end in (("a", 0, 6), ("c", 10, 15), ("b", 5, 11)):
        part = tmp_path / f"{name}.mp4"
        command = ["ffmpeg", "-v", "error", "-ss", str(start), "-to", str(end), "-i", str(clip)]
        subprocess.run([*command, "-c:v", "libx264", "-an", str(part)], check=True)
        added = _cli("flight", "add", str(scan_dir), str(part), "--workspace", str(workspace))
        assert added.returncode == 0, added.stderr
    env = {"DRONESCAN_SFM__EXHAUSTIVE_MAX_KEYFRAMES": "10"}
    ingest = _cli("ingest", "--scan", str(scan_dir), "--accept-quality")
    assert ingest.returncode == 0, ingest.stderr
    proc = _cli("sfm", "--scan", str(scan_dir), env=env)

    manifest = load_manifest(scan_dir / "sfm" / MANIFEST_NAME)
    assert manifest is not None
    assert proc.returncode == 0, (manifest.error, manifest.hints)
    assert manifest.metrics["merge_pairs"] > 0
    assert manifest.metrics["registration_ratio"] >= 0.9
    assert len(manifest.metrics["flights"]) == 3
