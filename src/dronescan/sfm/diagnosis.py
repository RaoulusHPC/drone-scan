# SPDX-License-Identifier: AGPL-3.0-or-later
"""Why a reconstruction fails, in numbers (KAN-99): read from COLMAP's database, CPU only.

* After matching, before the mapper: do the flights share an area? Image pairs of two flights
  with enough geometrically verified matches (``two_view_geometries``) connect them. Flights
  that are connected to none of the others can never be in the same model.
* After the mapper: features per image and matched pairs, and the passages of each video
  (video time from ``frames.parquet``) whose keyframes are not in the model.
* Where a bridge flight should go (KAN-38): the image pair of two separate parts with the
  most matches (raw or verified, even below the minimum) is the place where they come
  closest, usually the same doorway.

Only counts and times leave this module, never image content or paths.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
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
    # (image a, image b) of different flights → matches (the larger of raw and verified)
    cross_matches: dict[tuple[str, str], int] = field(default_factory=dict)


@dataclass(frozen=True)
class Bridge:
    """Where a bridge flight should connect a separate part with the rest (KAN-38).

    ``main`` and ``other``: flight and video time (s) on the connected and the separate side.
    ``matches`` is 0 if no image pair links the two sides; the place is then where one flight
    ends and the other begins.
    """

    main: tuple[str, float]
    other: tuple[str, float]
    matches: int


def flight_of(image: str) -> str:
    """Image names are ``<flight>/frames/<n>.jpg`` relative to ``ingest/``."""
    return image.split("/", 1)[0]


def read_match_stats(database: Path, min_matches: int) -> MatchStats | None:
    """None if the database cannot be read (the diagnosis is optional, never fatal)."""
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            names = dict(conn.execute("SELECT image_id, name FROM images"))
            features = [rows for (rows,) in conn.execute("SELECT rows FROM keypoints")]
            verified = conn.execute("SELECT pair_id, rows FROM two_view_geometries").fetchall()
            try:
                raw = conn.execute("SELECT pair_id, rows FROM matches").fetchall()
            except sqlite3.OperationalError:  # no raw matches stored: verified ones suffice
                raw = []
    except sqlite3.Error as exc:
        log.warning("sfm_database_unreadable", error=type(exc).__name__)
        return None
    links: dict[tuple[str, str], int] = {}
    cross: dict[tuple[str, str], int] = {}
    matched = 0
    for table, rows_of in ((verified, True), (raw, False)):
        for pair_id, rows in table:
            pair = _image_pair(pair_id, names)
            if pair is None:
                continue
            flights = (flight_of(pair[0]), flight_of(pair[1]))
            if rows_of and rows >= min_matches:
                matched += 1
                if flights[0] != flights[1]:
                    key = (min(flights), max(flights))
                    links[key] = links.get(key, 0) + 1
            if flights[0] != flights[1] and rows > 0:
                cross[pair] = max(cross.get(pair, 0), rows)
    return MatchStats(
        features_median=statistics.median(features) if features else None,
        matched_pairs=matched,
        flight_links=links,
        cross_matches=cross,
    )


def _image_pair(pair_id: int, names: Mapping[int, str]) -> tuple[str, str] | None:
    second = pair_id % _MAX_IMAGE_ID
    first = (pair_id - second) // _MAX_IMAGE_ID
    if first not in names or second not in names:
        return None
    return names[first], names[second]


def find_bridge(
    cross_matches: Mapping[tuple[str, str], int],
    times: Mapping[str, float],
    main: Collection[str],
    other: Collection[str],
) -> Bridge | None:
    """The place where the separate keyframes ``other`` come closest to ``main``.

    ``times`` maps every keyframe (in temporal order per flight, flights in scan order) to its
    video time. Without any matching pair: the end of the last main flight before the separate
    one and its start, or, if it comes first, its end and the start of the next main flight.
    Keyframes of the separate flights never count as the main side; None if nothing is left.
    """
    other_set = set(other)
    other_flights = {flight_of(image) for image in other_set}
    main_set = {image for image in main if flight_of(image) not in other_flights}
    if not main_set or not other_set:
        return None
    order = {image: index for index, image in enumerate(times)}
    best: tuple[int, int, str, str] | None = None
    for (a, b), rows in cross_matches.items():
        if a in other_set and b in main_set:
            a, b = b, a
        if a not in main_set or b not in other_set:
            continue
        candidate = (rows, -order.get(a, 0) - order.get(b, 0), a, b)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best is not None:
        rows, _, a, b = best
        return Bridge((flight_of(a), times[a]), (flight_of(b), times[b]), rows)
    sequence = list(times)
    first_other = min(other_set, key=order.__getitem__)
    before = [image for image in sequence[: order[first_other]] if image in main_set]
    if before:
        flight = flight_of(before[-1])
        last = [image for image in sequence if flight_of(image) == flight][-1]
        return Bridge((flight, times[last]), (flight_of(first_other), times[first_other]), 0)
    other_flight = flight_of(first_other)
    own = [image for image in sequence if flight_of(image) == other_flight]
    after = [image for image in sequence[order[own[-1]] :] if image in main_set]
    flight = flight_of(after[0])  # main_set is not empty and lies before or after
    start = [image for image in sequence if flight_of(image) == flight][0]
    return Bridge((flight, times[start]), (other_flight, times[own[-1]]), 0)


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
