// SPDX-License-Identifier: AGPL-3.0-or-later
// Pre-flight capture guide helpers (KAN-66, US-051).
import { describe, expect, it } from "vitest";
import {
  type CaptureGuide,
  germanNumber,
  parseGuide,
  parseSaved,
  parseTicks,
  patternLabels,
  progressText,
  savedText,
} from "../src/guide-view";

function guide(): CaptureGuide {
  return {
    checklist: [
      { id: "light", title: "Licht", details: ["Licht einschalten."] },
      { id: "battery", title: "Akku", details: ["Akkus voll laden."] },
    ],
    pattern: [{ id: "circle_room", text: "Jeden Raum einmal umrunden." }],
    max_speed_m_s: 0.5,
    max_turn_deg_s: 30,
    wall_distance_m: [1, 1.5],
  };
}

describe("parseGuide", () => {
  it("accepts the server answer", () => {
    /** Given a guide as the API sends it, When parsed, Then it is returned unchanged. */
    expect(parseGuide(guide())).toEqual(guide());
  });

  it.each([
    null,
    "text",
    { ...guide(), checklist: [{ id: "light", title: "Licht", details: "kein Array" }] },
    { ...guide(), pattern: [{ id: 3, text: "x" }] },
    { ...guide(), wall_distance_m: [1] },
    { ...guide(), max_turn_deg_s: "30" },
  ])("refuses a broken guide %#", (value) => {
    /** Given an answer without the guide's shape, When parsed, Then null (no half page). */
    expect(parseGuide(value)).toBeNull();
  });
});

describe("parseSaved", () => {
  it("reads a saved copy with its time", () => {
    const raw = JSON.stringify({ saved: "2026-12-07T10:00:00Z", guide: guide() });
    expect(parseSaved(raw)).toEqual({ saved: "2026-12-07T10:00:00Z", guide: guide() });
  });

  it.each([null, "", "{kaputt", JSON.stringify({ saved: "gestern", guide: guide() }), JSON.stringify({ saved: "2026-12-07T10:00:00Z" })])(
    "ignores a missing or broken copy %#",
    (raw) => {
      expect(parseSaved(raw)).toBeNull();
    },
  );
});

describe("labels", () => {
  it("formats numbers with a German decimal comma", () => {
    expect(germanNumber(0.5)).toBe("0,5");
    expect(germanNumber(1)).toBe("1");
    expect(germanNumber(1.25)).toBe("1,25");
  });

  it("labels the graphic with the API values", () => {
    /** Given limits from the server profile, When the graphic is labelled, Then it shows them. */
    expect(patternLabels({ ...guide(), max_turn_deg_s: 45 })).toEqual({
      wall: "1–1,5 m",
      speed: "≤ 0,5 m/s",
      turn: "≤ 45 °/s",
    });
  });

  it("names the date of a saved copy", () => {
    expect(savedText("2026-12-07T10:00:00Z")).toMatch(/^Server nicht erreichbar: gespeicherte Checkliste, Stand vom .*2026/);
  });
});

describe("ticks", () => {
  it("keeps only ids of the current checklist", () => {
    expect([...parseTicks(JSON.stringify(["light", "gone"]), guide())]).toEqual(["light"]);
  });

  it.each([null, "{", JSON.stringify({ light: true })])("starts empty on missing or broken ticks %#", (raw) => {
    expect(parseTicks(raw, guide()).size).toBe(0);
  });

  it("reports progress and readiness", () => {
    expect(progressText(1, 6)).toBe("1 von 6 erledigt");
    expect(progressText(6, 6)).toBe("Alles erledigt: bereit zum Flug.");
  });
});
