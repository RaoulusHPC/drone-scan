// SPDX-License-Identifier: AGPL-3.0-or-later
// Pre-flight capture guide (KAN-66, US-051): pure helpers for guide.html. All advice and limits
// come from GET /api/capture-guide (the same sentences as the quality ampel, KAN-99); the last
// answer is kept on the device so the checklist also works in the flat without the server.

export interface GuideItem {
  id: string;
  title: string;
  details: string[];
}

export interface GuideStep {
  id: string;
  text: string;
}

export interface CaptureGuide {
  checklist: GuideItem[];
  pattern: GuideStep[];
  max_speed_m_s: number;
  max_turn_deg_s: number;
  wall_distance_m: [number, number];
}

/** What the device keeps: the last guide of the server and when it was fetched (ISO time). */
export interface SavedGuide {
  saved: string;
  guide: CaptureGuide;
}

export const GUIDE_KEY = "drone-scan:capture-guide";
export const TICKS_KEY = "drone-scan:capture-guide-ticks";

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((entry) => typeof entry === "string");
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** The guide if ``value`` has its shape (server answer or saved copy), else null. */
export function parseGuide(value: unknown): CaptureGuide | null {
  if (typeof value !== "object" || value === null) return null;
  const guide = value as Record<string, unknown>;
  const checklist = guide["checklist"];
  const pattern = guide["pattern"];
  const wall = guide["wall_distance_m"];
  const itemsOk =
    Array.isArray(checklist) &&
    checklist.every((item: unknown) => {
      const entry = item as Record<string, unknown> | null;
      return typeof entry?.["id"] === "string" && typeof entry["title"] === "string" && isStringArray(entry["details"]);
    });
  const stepsOk =
    Array.isArray(pattern) &&
    pattern.every((step: unknown) => {
      const entry = step as Record<string, unknown> | null;
      return typeof entry?.["id"] === "string" && typeof entry["text"] === "string";
    });
  const wallOk = Array.isArray(wall) && wall.length === 2 && wall.every(isFiniteNumber);
  if (!itemsOk || !stepsOk || !wallOk) return null;
  if (!isFiniteNumber(guide["max_speed_m_s"]) || !isFiniteNumber(guide["max_turn_deg_s"])) return null;
  return value as CaptureGuide;
}

/** The saved copy from ``raw`` (localStorage text), or null if missing or broken. */
export function parseSaved(raw: string | null): SavedGuide | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as { saved?: unknown; guide?: unknown };
    const guide = parseGuide(value.guide);
    if (!guide || typeof value.saved !== "string" || Number.isNaN(Date.parse(value.saved))) return null;
    return { saved: value.saved, guide };
  } catch {
    return null;
  }
}

/** ``0.5`` → ``0,5``, ``1`` → ``1`` (German decimal comma). */
export function germanNumber(value: number): string {
  return String(Number(value.toFixed(2))).replace(".", ",");
}

/** Labels of the flight pattern graphic. */
export function patternLabels(guide: CaptureGuide): { wall: string; speed: string; turn: string } {
  const [near, far] = guide.wall_distance_m;
  return {
    wall: `${germanNumber(near)}–${germanNumber(far)} m`,
    speed: `≤ ${germanNumber(guide.max_speed_m_s)} m/s`,
    turn: `≤ ${germanNumber(guide.max_turn_deg_s)} °/s`,
  };
}

/** Note above a saved copy shown because the server is unreachable. */
export function savedText(saved: string): string {
  const date = new Date(saved).toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" });
  return `Server nicht erreichbar: gespeicherte Checkliste, Stand vom ${date}.`;
}

/** The ticked item ids from ``raw`` (localStorage text); unknown ids are dropped. */
export function parseTicks(raw: string | null, guide: CaptureGuide): Set<string> {
  const known = new Set(guide.checklist.map((item) => item.id));
  try {
    const value: unknown = raw ? JSON.parse(raw) : [];
    return new Set(isStringArray(value) ? value.filter((id) => known.has(id)) : []);
  } catch {
    return new Set();
  }
}

/** Progress line under the checklist. */
export function progressText(ticked: number, total: number): string {
  return ticked >= total ? "Alles erledigt: bereit zum Flug." : `${ticked} von ${total} erledigt`;
}
