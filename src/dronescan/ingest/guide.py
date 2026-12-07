# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pre-flight capture guide (KAN-66, US-051): checklist and flight pattern for the viewer.

Built from the same hint sentences and profile limits as the quality ampel (KAN-34, KAN-99), so
the advice before the flight and the warnings after it never disagree.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from dronescan.common.config import IngestSettings
from dronescan.ingest import hints


class GuideItem(BaseModel):
    id: str = Field(description="Stable key of the item (the viewer stores ticks by it).")
    title: str
    details: list[str] = Field(description="Concrete advice in German, one sentence each.")


class GuideStep(BaseModel):
    id: str
    text: str


class CaptureGuide(BaseModel):
    checklist: list[GuideItem]
    pattern: list[GuideStep] = Field(description="Flight pattern steps for the graphic.")
    max_speed_m_s: float = Field(description="Highest speed through the room (m/s).")
    max_turn_deg_s: float = Field(description="Highest turning speed (°/s), as in the ampel.")
    wall_distance_m: tuple[float, float] = Field(description="Distance to the walls (m).")


def capture_guide(settings: IngestSettings) -> CaptureGuide:
    turn = hints.turn_hint(settings.max_turn_deg_s)
    return CaptureGuide(
        checklist=[
            GuideItem(
                id="light",
                title="Licht",
                details=[hints.HINT_DAYLIGHT, hints.HINT_AVOID_BACKLIGHT],
            ),
            GuideItem(
                id="doors",
                title="Türen",
                details=[hints.HINT_DOORS_OPEN, hints.HINT_DOORWAYS_TWICE],
            ),
            GuideItem(
                id="tags",
                title="AprilTags",
                details=[hints.HINT_TAGS, hints.HINT_LOW_TEXTURE, hints.HINT_MIRRORS_GLASS],
            ),
            GuideItem(
                id="propeller_guard",
                title="Propellerschutz",
                details=[hints.HINT_PROPELLER_GUARD, hints.HINT_NOBODY_INSIDE],
            ),
            GuideItem(
                id="battery",
                title="Akku",
                details=[hints.HINT_BATTERY_CHARGED, hints.HINT_BATTERY_PER_AREA],
            ),
            GuideItem(
                id="flight",
                title="Langsam fliegen",
                details=[hints.HINT_MOVE_SLOWLY, turn, hints.HINT_WALL_DISTANCE],
            ),
        ],
        pattern=[
            GuideStep(id="circle_room", text=hints.HINT_CIRCLE_ROOM),
            GuideStep(id="doorways_twice", text=hints.HINT_DOORWAYS_TWICE),
        ],
        max_speed_m_s=hints.MAX_SPEED_M_S,
        max_turn_deg_s=settings.max_turn_deg_s,
        wall_distance_m=hints.WALL_DISTANCE_M,
    )
