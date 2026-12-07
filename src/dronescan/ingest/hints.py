# SPDX-License-Identifier: AGPL-3.0-or-later
"""Capture-guidance hints (German, user-facing) shared by the stage and quality checks.

One wording per real-world cause (KAN-33, KAN-34), so a pilot reading several hints never
sees two slightly different sentences for the same advice.
Time ranges name passages of the video (``m:ss``), never image content (KAN-99).
"""

from __future__ import annotations

from collections.abc import Sequence

# Capture limits from spike-01 (US-004) without a stage that measures them; the measured limits
# (e.g. ``ingest.max_turn_deg_s``) live in the profile.
MAX_SPEED_M_S = 0.5
WALL_DISTANCE_M = (1.0, 1.5)


def german_number(value: float) -> str:
    """``0.5`` → ``0,5``, ``1.0`` → ``1`` (German decimal comma, no trailing zeros)."""
    return f"{value:g}".replace(".", ",")


HINT_MOVE_SLOWLY = (
    "Kamera während der Aufnahme langsam und stetig durch den Raum bewegen "
    f"(≤ {german_number(MAX_SPEED_M_S)} m/s)."
)
HINT_RECORD_LONGER = "Länger aufnehmen: mindestens 30 Sekunden pro Raum."
HINT_LIGHTS_ON = "Licht einschalten, damit die Bilder nicht verwackeln."
HINT_DAYLIGHT = "Licht einschalten und möglichst bei Tageslicht aufnehmen."
HINT_AVOID_BACKLIGHT = (
    "Nicht direkt gegen Fenster oder helles Licht filmen, Lichtquelle besser im Rücken halten."
)
HINT_KEEP_MOVING = (
    "Nicht an einer Stelle verweilen, stetig weiterbewegen und neue Blickwinkel zeigen."
)
HINT_TURN_SLOWLY = (
    "Langsamer drehen und schwenken: höchstens {max_deg_s} °/s, eine volle Drehung also "
    "frühestens in {full_turn_s:g} Sekunden."
)
HINT_LOW_TEXTURE = (
    "Wände mit wenig Struktur: näher an Möbel und Kanten fliegen und 2 bis 4 AprilTags aufhängen."
)
HINT_DOORWAYS_TWICE = (
    "Türdurchgänge doppelt fliegen (hin und zurück), damit die Flüge einen gemeinsamen Bereich "
    "haben."
)
# Pre-flight guide only (KAN-66): advice the ampel cannot measure in the video.
HINT_DOORS_OPEN = "Innentüren ganz öffnen und Durchgänge frei räumen."
HINT_TAGS = (
    "2 bis 4 AprilTags (tag36h11) mit bekannter Kantenlänge pro Wohnung gut sichtbar aufhängen, "
    "nicht nur in einem Raum."
)
HINT_MIRRORS_GLASS = (
    "Spiegel und große Glasflächen notieren oder abdecken, sie verwirren die Rekonstruktion."
)
HINT_PROPELLER_GUARD = "Propellerschutz montieren und vor dem Start auf festen Sitz prüfen."
HINT_NOBODY_INSIDE = "Während des Flugs keine Personen oder Tiere im Gebäude."
HINT_BATTERY_CHARGED = "Akkus voll laden, Ersatzakku bereitlegen."
HINT_BATTERY_PER_AREA = (
    "Pro Akku einen zusammenhängenden Bereich fliegen und rechtzeitig landen; der nächste Flug "
    "beginnt am letzten Türdurchgang."
)
HINT_WALL_DISTANCE = (
    f"Wände in {german_number(WALL_DISTANCE_M[0])} bis {german_number(WALL_DISTANCE_M[1])} m "
    "Abstand abfliegen."
)
HINT_CIRCLE_ROOM = (
    f"Jeden Raum einmal umrunden, Wände in {german_number(WALL_DISTANCE_M[0])} bis "
    f"{german_number(WALL_DISTANCE_M[1])} m Abstand, Kamera zur Raummitte und zu den Wänden."
)


def turn_hint(max_deg_s: float) -> str:
    return HINT_TURN_SLOWLY.format(
        max_deg_s=german_number(max_deg_s), full_turn_s=round(360 / max_deg_s)
    )


def format_time(seconds: float) -> str:
    """Video time as ``m:ss`` (rounded down to whole seconds)."""
    whole = max(int(seconds), 0)
    return f"{whole // 60}:{whole % 60:02d}"


def _range(start: float, end: float) -> str:
    first, last = format_time(start), format_time(end)
    return first if first == last else f"{first}–{last}"


def format_ranges(ranges: Sequence[tuple[float, float]], limit: int) -> str:
    """``0:12–0:18, 1:05–1:07`` (the first ``limit`` passages, then ``und N weitere``)."""
    shown = [_range(start, end) for start, end in ranges[:limit]]
    rest = len(ranges) - limit
    return ", ".join(shown) + (f" und {rest} weitere" if rest > 0 else "")
