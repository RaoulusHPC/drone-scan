# SPDX-License-Identifier: AGPL-3.0-or-later
"""Several flights in one model (KAN-38): image pairs between flights, CPU only.

Sequential matching only compares neighbours in name order, so two flights meet only where
one ends and the next begins (``f01`` end, ``f02`` start). If a flight starts where another
than the previous one ended, or flights overlap in the middle, the pairs between them are
missing and the mapper splits the scan. These pairs are matched in addition:

* the **edges** of every flight (first and last keyframes, where a battery change usually
  happens at a doorway) against a **sample** of every other flight, and
* edge against edge completely.

The list is limited to a budget: first the sample gets sparser, then the edges get shorter;
at the smallest setting (one keyframe per edge) the list is cut to the budget.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
from itertools import combinations

Pair = tuple[str, str]


def _edges(images: Sequence[str], count: int) -> list[str]:
    if 2 * count >= len(images):
        return list(images)
    return list(images[:count]) + list(images[-count:])


def _pairs_between(
    first: Sequence[str], second: Sequence[str], edge: int, stride: int
) -> set[Pair]:
    edges_a, edges_b = _edges(first, edge), _edges(second, edge)
    sample_a, sample_b = first[::stride], second[::stride]
    pairs = {(a, b) for a in edges_a for b in edges_b}
    pairs.update((a, b) for a in edges_a for b in sample_b)
    pairs.update((a, b) for a in sample_a for b in edges_b)
    return pairs


def _all_pairs(flights: Mapping[str, Sequence[str]], edge: int, stride: int) -> set[Pair]:
    pairs: set[Pair] = set()
    for first, second in combinations(flights.values(), 2):
        pairs |= _pairs_between(first, second, edge, stride)
    return pairs


def merge_pairs(
    flights: Mapping[str, Sequence[str]], edge: int, stride: int, max_pairs: int
) -> list[Pair]:
    """Pairs of keyframes of different flights, at most ``max_pairs``, in a stable order.

    ``flights`` maps every flight to its keyframes in temporal order. A pair keeps the order of
    the flights (image of the earlier flight first).
    """
    if len(flights) < 2 or max_pairs <= 0:
        return []
    longest = max(len(images) for images in flights.values())
    order = {image: index for index, image in enumerate(i for f in flights.values() for i in f)}
    pairs: set[Pair] = set()
    while edge >= 1:
        step = stride
        while True:
            pairs = _all_pairs(flights, edge, step)
            if len(pairs) <= max_pairs:
                break
            if step >= longest:
                break
            step *= 2
        if len(pairs) <= max_pairs:
            break
        edge //= 2
    ordered = sorted(pairs, key=lambda pair: (order[pair[0]], order[pair[1]]))
    return ordered[:max_pairs]


@lru_cache(maxsize=256)
def merge_pair_count(sizes: tuple[int, ...], edge: int, stride: int, max_pairs: int) -> int:
    """How many pairs `merge_pairs` chooses for flights of ``sizes`` keyframes (remaining-time
    estimate, KAN-103): the same selection on placeholder names, so the two cannot drift apart."""
    flights = {
        f"f{i:02d}": [f"f{i:02d}/{n:06d}" for n in range(size)] for i, size in enumerate(sizes)
    }
    return len(merge_pairs(flights, edge, stride, max_pairs))


def pair_list(pairs: Sequence[Pair]) -> str:
    """Text for ``matches_importer --match_type pairs``: one pair of image names per line."""
    return "".join(f"{a} {b}\n" for a, b in pairs)
