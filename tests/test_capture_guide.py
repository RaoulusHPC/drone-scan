# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pre-flight capture guide (KAN-66, US-051): checklist and flight pattern from one source."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from dronescan.common.config import load_settings
from dronescan.ingest import hints
from dronescan.ingest.guide import capture_guide
from tests.test_server import client, make_client, server_settings, workspace  # noqa: F401


def all_texts(items: list[list[str]]) -> list[str]:
    return [text for details in items for text in details]


def test_checklist_covers_light_doors_tags_propeller_guard_and_battery() -> None:
    """Given the shipped profile
    When the capture guide is built
    Then the checklist has the items light, doors, tags, propeller guard and battery (AC 1),
    each with a title and at least one concrete sentence.
    """
    guide = capture_guide(load_settings().ingest)

    ids = [item.id for item in guide.checklist]
    assert {"light", "doors", "tags", "propeller_guard", "battery"} <= set(ids)
    assert len(ids) == len(set(ids))
    for item in guide.checklist:
        assert item.title
        assert item.details and all(text.strip() for text in item.details)


def test_flight_pattern_circles_each_room_and_flies_doorways_twice() -> None:
    """Given the shipped profile
    When the capture guide is built
    Then the flight pattern says to circle each room at wall distance and to fly doorways
    twice (AC 1), and names the wall distance as numbers for the graphic.
    """
    guide = capture_guide(load_settings().ingest)

    steps = {step.id: step.text for step in guide.pattern}
    assert steps["circle_room"] == hints.HINT_CIRCLE_ROOM
    assert "1 bis 1,5 m" in steps["circle_room"]
    assert steps["doorways_twice"] == hints.HINT_DOORWAYS_TWICE
    assert guide.wall_distance_m == (1.0, 1.5)


def test_wording_is_the_same_as_in_the_quality_ampel() -> None:
    """Given the hints the quality ampel of ingest gives (KAN-99)
    When the capture guide is built
    Then it uses exactly the same sentences for light, doorways, speed and turning ([PM]).
    """
    settings = load_settings().ingest
    guide = capture_guide(settings)

    texts = all_texts([item.details for item in guide.checklist])
    assert hints.HINT_DAYLIGHT in texts
    assert hints.HINT_DOORWAYS_TWICE in texts
    assert hints.HINT_MOVE_SLOWLY in texts
    assert hints.turn_hint(settings.max_turn_deg_s) in texts
    assert hints.HINT_LOW_TEXTURE in texts
    # the speed sentence keeps its wording from KAN-33/KAN-34
    assert hints.HINT_MOVE_SLOWLY == (
        "Kamera während der Aufnahme langsam und stetig durch den Raum bewegen (≤ 0,5 m/s)."
    )


@pytest.mark.parametrize("max_turn", [30.0, 45.0])
def test_turn_limit_follows_the_profile(max_turn: float) -> None:
    """Given a profile with a turning limit
    When the capture guide is built
    Then the limit in the checklist and in the numbers is the profile's value, not a copy.
    """
    settings = load_settings().ingest.model_copy(update={"max_turn_deg_s": max_turn})
    guide = capture_guide(settings)

    assert guide.max_turn_deg_s == max_turn
    assert hints.turn_hint(max_turn) in all_texts([item.details for item in guide.checklist])
    assert f"{max_turn:g} °/s" in hints.turn_hint(max_turn)
    assert guide.max_speed_m_s == hints.MAX_SPEED_M_S


def test_turn_limit_uses_a_german_decimal_comma() -> None:
    """Given a turning limit with decimals, When the hint is written, Then it reads 22,5 °/s,
    like the label of the flight pattern graphic in the viewer."""
    assert "höchstens 22,5 °/s" in hints.turn_hint(22.5)


def test_endpoint_serves_the_guide_of_the_server_profile(
    make_client: Callable[..., TestClient],  # noqa: F811
) -> None:
    """Given a server whose profile turns at most 40 °/s
    When GET /api/capture-guide is called
    Then it returns the checklist and pattern with that limit, and the endpoint is documented.
    """
    settings = server_settings()
    ingest = settings.ingest.model_copy(update={"max_turn_deg_s": 40.0})
    api = make_client(settings.model_copy(update={"ingest": ingest}))

    response = api.get("/api/capture-guide")

    assert response.status_code == 200
    body = response.json()
    assert body["max_turn_deg_s"] == 40.0
    assert body["wall_distance_m"] == [1.0, 1.5]
    assert {item["id"] for item in body["checklist"]} >= {
        "light",
        "doors",
        "tags",
        "propeller_guard",
        "battery",
    }
    assert hints.turn_hint(40.0) in all_texts([item["details"] for item in body["checklist"]])
    assert "/api/capture-guide" in api.get("/api/openapi.json").json()["paths"]
