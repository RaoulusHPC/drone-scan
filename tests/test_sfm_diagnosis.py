# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stage `sfm`: why a reconstruction fails, in numbers (KAN-99).

CPU only: the fake docker of `tests/test_sfm.py` leaves a real COLMAP database with chosen
feature and match counts; no images, no private clips.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dronescan.common.config import load_settings
from dronescan.common.stage import ExitCode
from dronescan.sfm.diagnosis import (
    flight_groups,
    join_flights,
    read_match_stats,
    unregistered_passages,
)
from tests.test_sfm import FakeDocker, docker, make_scan, sfm

__all__ = ["docker"]  # fixture re-exported from test_sfm

STRONG = 100  # verified matches of an overlapping pair


def names(flight: str, count: int) -> list[str]:
    """Keyframe names as `ingest` writes them; `make_scan` puts keyframe n at n/2 s."""
    return [f"{flight}/frames/{number:06d}.jpg" for number in range(1, count + 1)]


def chain(images: list[str]) -> list[tuple[str, str, int]]:
    """Consecutive keyframes overlap, as in a steady recording."""
    return [(a, b, STRONG) for a, b in zip(images, images[1:], strict=False)]


# ---------- database ----------


def test_match_stats_count_features_pairs_and_links_between_flights(tmp_path: Path) -> None:
    """Given a COLMAP database with two flights, one strong pair between them and one weak,
    When read,
    Then the median features, the strong pairs and the link between the flights are counted.
    """
    database = tmp_path / "database.db"
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE images (image_id INTEGER PRIMARY KEY, name TEXT, camera_id INT)")
    conn.execute("CREATE TABLE keypoints (image_id INTEGER PRIMARY KEY, rows INT, cols INT, data)")
    conn.execute(
        "CREATE TABLE two_view_geometries (pair_id INTEGER PRIMARY KEY, rows INT, cols INT, "
        "data, config INT)"
    )
    images = ["f01/frames/1.jpg", "f01/frames/2.jpg", "f02/frames/1.jpg"]
    for index, (name, features) in enumerate(zip(images, [100, 300, 200], strict=True), 1):
        conn.execute("INSERT INTO images VALUES (?, ?, 1)", (index, name))
        conn.execute("INSERT INTO keypoints VALUES (?, ?, 6, NULL)", (index, features))
    for a, b, rows in [(1, 2, 50), (2, 3, 40), (1, 3, 5)]:
        conn.execute(
            "INSERT INTO two_view_geometries VALUES (?, ?, 2, NULL, 2)", (a * 2147483647 + b, rows)
        )
    conn.commit()
    conn.close()

    stats = read_match_stats(database, min_matches=15)

    assert stats is not None
    assert stats.features_median == 200
    assert stats.matched_pairs == 2
    assert stats.flight_links == {("f01", "f02"): 1}


def test_database_path_may_contain_uri_characters(tmp_path: Path) -> None:
    """Given a workspace path with %, ? and #, Then the database is still read."""
    folder = tmp_path / "50% ?#"
    folder.mkdir()
    conn = sqlite3.connect(folder / "database.db")
    conn.execute("CREATE TABLE images (image_id INTEGER PRIMARY KEY, name TEXT, camera_id INT)")
    conn.execute("CREATE TABLE keypoints (image_id INTEGER PRIMARY KEY, rows INT, cols INT, data)")
    conn.execute("CREATE TABLE two_view_geometries (pair_id INTEGER PRIMARY KEY, rows INT)")
    conn.commit()
    conn.close()

    stats = read_match_stats(folder / "database.db", 15)

    assert stats is not None and stats.matched_pairs == 0


def test_unreadable_database_gives_no_diagnosis(tmp_path: Path) -> None:
    """Given a file that is no SQLite database, Then there is no diagnosis (and no crash)."""
    broken = tmp_path / "database.db"
    broken.write_text("not a database")

    assert read_match_stats(broken, 15) is None
    assert read_match_stats(tmp_path / "missing.db", 15) is None


def test_flight_groups_follow_the_links() -> None:
    """Given three flights, f01 and f03 linked, f02 alone,
    When grouped, Then the group with most keyframes comes first, f02 is its own group.
    """
    keyframes = {"f01": 30, "f02": 50, "f03": 30}

    groups = flight_groups(keyframes, {("f01", "f03"): 4}, min_pairs=1)

    assert groups == [["f01", "f03"], ["f02"]]
    assert flight_groups(keyframes, {("f01", "f03"): 4}, min_pairs=5) == [["f02"], ["f01"], ["f03"]]
    assert join_flights(["f01", "f02", "f03"]) == "f01, f02 und f03"


def test_unregistered_passages_are_runs_of_missing_keyframes() -> None:
    """Given keyframes every 0.5 s of which a run of three and a single one are missing,
    When the passages are collected with a minimum of 2 keyframes,
    Then only the run is named, with the video time of its first and last keyframe.
    """
    images = names("f01", 10)
    times = {image: number / 2 for number, image in enumerate(images, start=1)}
    registered = [image for i, image in enumerate(images) if i not in (3, 4, 5, 8)]

    assert unregistered_passages(times, registered, min_keyframes=2) == {"f01": [(2.0, 3.0)]}


# ---------- AC2: flights without a common area ----------


def test_disconnected_flights_stop_before_the_mapper(tmp_path: Path, docker: FakeDocker) -> None:
    """Given two flights of the same size whose images never match each other,
    When the stage runs,
    Then it stops with exit 20 `sfm.flights_disconnected` before the (long) mapper, and the
    hint names both flights and the remedy (doorway twice or AprilTag).
    """
    scan_dir = make_scan(tmp_path / "scan", 50, 50)
    docker.database(2000, chain(names("f01", 50)) + chain(names("f02", 50)))

    result = sfm(scan_dir)

    assert result.exit_code is ExitCode.QUALITY_INSUFFICIENT
    assert result.manifest.error_code == "sfm.flights_disconnected"
    assert "mapper" not in docker.commands()
    assert "2 Gruppen" in (result.manifest.error or "")
    hint = result.manifest.hints[0]
    assert hint.startswith("Flug f02 hat keinen gemeinsamen Bereich mit Flug f01")
    assert "Türbereich" in hint and "AprilTag" in hint
    assert result.manifest.metrics["flight_groups"] == [["f01"], ["f02"]]


def test_small_disconnected_flight_is_named_but_the_rest_is_reconstructed(
    tmp_path: Path, docker: FakeDocker
) -> None:
    """Given a large flight and a small one without a common area,
    When the stage runs,
    Then the large flight alone reaches the minimum: the mapper runs, and a warning and a
    hint name the missing flight (once, not again as "nur 0 von 10 verortet").
    """
    scan_dir = make_scan(tmp_path / "scan", 90, 10)
    docker.database(2000, chain(names("f01", 90)) + chain(names("f02", 10)))
    docker.models(90)

    result = sfm(scan_dir)

    assert result.exit_code is ExitCode.OK
    assert "mapper" in docker.commands()
    assert any("Flug f02 hat keinen gemeinsamen Bereich" in w for w in result.manifest.warnings)
    flight_hints = [hint for hint in result.manifest.hints if hint.startswith("Flug f02")]
    assert len(flight_hints) == 1 and "AprilTag" in flight_hints[0]


def test_connected_flights_are_not_reported(tmp_path: Path, docker: FakeDocker) -> None:
    """Given two flights that overlap in one doorway (one strong image pair),
    When the stage runs, Then they form one group and nothing is reported.
    """
    scan_dir = make_scan(tmp_path / "scan", 50, 50)
    first, second = names("f01", 50), names("f02", 50)
    docker.database(2000, chain(first) + chain(second) + [(first[-1], second[0], STRONG)])
    docker.models(100)

    result = sfm(scan_dir)

    assert result.exit_code is ExitCode.OK
    assert result.manifest.metrics["flight_groups"] == [["f01", "f02"]]
    assert result.manifest.warnings == []


# ---------- AC3: sfm.no_model with numbers ----------


def test_no_model_names_features_and_pairs(scan: Path, docker: FakeDocker) -> None:
    """Given images with few features that hardly match (plain walls),
    When no model is built,
    Then `sfm.no_model` names the median features and matched pairs, and the first hints
    blame texture and overlap with numbers before the general advice.
    """
    images = names("f01", 10)
    docker.database(120, [(images[0], images[1], STRONG)])

    result = sfm(scan)

    assert result.exit_code is ExitCode.QUALITY_INSUFFICIENT
    assert result.manifest.error_code == "sfm.no_model"
    error = result.manifest.error or ""
    assert "10 Einzelbildern" in error
    assert "im Median 120 Bildmerkmale je Bild, 1 Bildpaar mit" in error
    assert "Kein Flug ist verortet (f01: 0 von 10)" in error
    assert result.manifest.hints[0].startswith("Im Median nur 120 Bildmerkmale je Bild")
    assert result.manifest.hints[1].startswith("Nur 1 Bildpaar mit genug Übereinstimmungen")
    assert result.manifest.metrics["features_median"] == 120
    assert result.manifest.metrics["matched_pairs"] == 1


def test_partial_model_names_the_missing_passages(tmp_path: Path, docker: FakeDocker) -> None:
    """Given 100 keyframes (one every 0.5 s) of which the last 30 are not in the model,
    When the stage fails (70 %),
    Then a hint names the passage of the video (time only) that should be recorded again.
    """
    scan_dir = make_scan(tmp_path / "scan", 100)
    docker.database(2000, chain(names("f01", 100)))
    docker.models(70, 30)

    result = sfm(scan_dir)

    assert result.exit_code is ExitCode.QUALITY_INSUFFICIENT
    passage = [hint for hint in result.manifest.hints if "nicht verortet bei" in hint]
    assert passage == [
        "Flug f01: nicht verortet bei 0:35–0:50 (Zeit im Video). Diese Stellen langsamer und "
        "mit mehr Überlappung erneut aufnehmen."
    ]
    assert result.manifest.metrics["unregistered_passages"] == {"f01": [[35.5, 50.0]]}
    assert not any(hint.startswith("Im Median") for hint in result.manifest.hints)


def test_profile_has_the_diagnosis_values() -> None:
    """Given the shipped profile, Then one overlapping pair connects flights (never stop a
    scan the mapper could still connect) at COLMAP's own minimum of matches."""
    cfg = load_settings().sfm

    assert cfg.min_link_pairs == 1
    assert cfg.min_link_matches == 15


@pytest.fixture
def scan(tmp_path: Path) -> Path:
    return make_scan(tmp_path / "scan", 10)
