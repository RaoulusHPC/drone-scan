# SPDX-License-Identifier: AGPL-3.0-or-later
"""Why a reconstruction fails, in numbers (KAN-99): read from COLMAP's database, CPU only.

* After matching, before the mapper: do the flights share an area? Image pairs of two flights
  with enough geometrically verified matches (``two_view_geometries``) connect them. Flights
  that are connected to none of the others can never be in the same model.
* After the mapper: features per image and matched pairs, and the passages of each video
  (video time from ``frames.parquet``) whose keyframes are not in the model.

Only counts and times leave this module, never image content or paths.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import structlog

_MAX_IMAGE_ID = 2147483647  # COLMAP: pair_id = image_id1 * this + image_id2 (id1 < id2)

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class MatchStats:
    """Counts from ``database.db`` after matching."""

    features_median: float | None  # keypoints per image
    matched_pairs: int  # image pairs with at least ``min_matches`` verified matches
    flight_links: dict[tuple[str, str], int]  # (flight a < flight b) → such pairs between them


def flight_of(image: str) -> str:
    """Image names are ``<flight>/frames/<n>.jpg`` relative to ``ingest/``."""
    return image.split("/", 1)[0]


def read_match_stats(database: Path, min_matches: int) -> MatchStats | None:
    """None if the database cannot be read (the diagnosis is optional, never fatal)."""
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            names = dict(conn.execute("SELECT image_id, name FROM images"))
            features = [rows for (rows,) in conn.execute("SELECT rows FROM keypoints")]
            pairs = conn.execute(
                "SELECT pair_id FROM two_view_geometries WHERE rows >= ?", (min_matches,)
            ).fetchall()
    except sqlite3.Error as exc:
        log.warning("sfm_database_unreadable", error=type(exc).__name__)
        return None
    links: dict[tuple[str, str], int] = {}
    for (pair_id,) in pairs:
        second = pair_id % _MAX_IMAGE_ID
        first = (pair_id - second) // _MAX_IMAGE_ID
        if first not in names or second not in names:
            continue
        a, b = sorted((flight_of(names[first]), flight_of(names[second])))
        if a != b:
            links[(a, b)] = links.get((a, b), 0) + 1
    return MatchStats(
        features_median=statistics.median(features) if features else None,
        matched_pairs=len(pairs),
        flight_links=links,
    )


def flight_groups(
    keyframes: Mapping[str, int], links: Mapping[tuple[str, str], int], min_pairs: int
) -> list[list[str]]:
    """Flights connected by at least ``min_pairs`` matched image pairs, as groups.

    ``keyframes`` maps every flight to its keyframe count; the group with the most keyframes
    comes first, flights within a group in their order.
    """
    parent = {flight: flight for flight in keyframes}

    def root(flight: str) -> str:
        while parent[flight] != flight:
            parent[flight] = parent[parent[flight]]
            flight = parent[flight]
        return flight

    for (a, b), count in links.items():
        if count >= min_pairs and a in parent and b in parent:
            parent[root(a)] = root(b)
    groups: dict[str, list[str]] = {}
    for flight in keyframes:
        groups.setdefault(root(flight), []).append(flight)
    return sorted(groups.values(), key=lambda group: -sum(keyframes[f] for f in group))


def unregistered_passages(
    times: Mapping[str, float], registered: Iterable[str], min_keyframes: int
) -> dict[str, list[tuple[float, float]]]:
    """Per flight: runs of at least ``min_keyframes`` consecutive keyframes not in the model.

    ``times`` maps every keyframe (in temporal order per flight) to its video time.
    """
    inside = set(registered)
    passages: dict[str, list[tuple[float, float]]] = {}
    run: list[float] = []
    current: str | None = None

    def close() -> None:
        if current is not None and len(run) >= min_keyframes:
            passages.setdefault(current, []).append((run[0], run[-1]))
        run.clear()

    for image, time in times.items():
        flight = flight_of(image)
        if flight != current:
            close()
            current = flight
        if image in inside:
            close()
        else:
            run.append(time)
    close()
    return passages


def pairs_text(count: int) -> str:
    return f"{count} Bildpaar" if count == 1 else f"{count} Bildpaare"


def join_flights(flights: Sequence[str]) -> str:
    """``f01``, ``f01 und f02``, ``f01, f02 und f03``."""
    if len(flights) <= 1:
        return "".join(flights)
    return f"{', '.join(flights[:-1])} und {flights[-1]}"
