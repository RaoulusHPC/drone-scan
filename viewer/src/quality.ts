// SPDX-License-Identifier: AGPL-3.0-or-later
// Capture quality ampel (KAN-34 report, shown here per KAN-43). Source: `metrics.quality` in
// `ingest/manifest.json` (dronescan.ingest.quality.ScanQuality): overall light, one light per
// flight and deduplicated German hints.

export type Light = "grün" | "gelb" | "rot";

export interface ScanQuality {
  readonly overall: Light;
  readonly flights: Readonly<Record<string, Light>>;
  readonly hints: readonly string[];
  /** Red, but processed anyway on request (`ingest --accept-quality`, KAN-99). */
  readonly accepted: boolean;
}

export const ACCEPTED_NOTE = "Trotz roter Ampel auf Wunsch verarbeitet: Das Modell kann Lücken haben.";

const LIGHTS: readonly Light[] = ["grün", "gelb", "rot"];

export const LIGHT_LABEL: Readonly<Record<Light, string>> = {
  grün: "Aufnahmequalität gut",
  gelb: "Aufnahmequalität eingeschränkt",
  rot: "Aufnahmequalität unzureichend",
};

/** CSS class suffix per light (ASCII, for the stylesheet). */
export const LIGHT_CLASS: Readonly<Record<Light, string>> = {
  grün: "green",
  gelb: "yellow",
  rot: "red",
};

function isLight(value: unknown): value is Light {
  return typeof value === "string" && (LIGHTS as readonly string[]).includes(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Extracts the scan quality from a parsed `ingest/manifest.json`. Returns null if the manifest
 * carries no (valid) quality report, so the viewer simply shows no ampel.
 */
export function parseQuality(manifest: unknown): ScanQuality | null {
  if (!isRecord(manifest) || !isRecord(manifest["metrics"])) return null;
  const quality = manifest["metrics"]["quality"];
  if (!isRecord(quality) || !isLight(quality["overall"])) return null;
  const flights: Record<string, Light> = {};
  if (isRecord(quality["flights"])) {
    for (const [id, light] of Object.entries(quality["flights"])) {
      if (isLight(light)) flights[id] = light;
    }
  }
  const rawHints = quality["hints"];
  const hints = Array.isArray(rawHints)
    ? rawHints.filter((h): h is string => typeof h === "string")
    : [];
  return { overall: quality["overall"], flights, hints, accepted: quality["accepted"] === true };
}

export interface QualityView {
  readonly light: Light;
  readonly cssClass: string;
  readonly title: string;
  readonly flights: readonly { id: string; light: Light; cssClass: string; label: string }[];
  readonly hints: readonly string[];
  /** Shown above the hints; null when there is nothing to note. */
  readonly note: string | null;
}

/** Display model of the ampel; flights are listed only when there is more than one. */
export function qualityView(q: ScanQuality): QualityView {
  const ids = Object.keys(q.flights).sort();
  return {
    light: q.overall,
    cssClass: LIGHT_CLASS[q.overall],
    title: LIGHT_LABEL[q.overall],
    flights:
      ids.length > 1
        ? ids.map((id) => {
            const light = q.flights[id] as Light;
            return { id, light, cssClass: LIGHT_CLASS[light], label: `Flug ${id}: ${light}` };
          })
        : [],
    hints: q.overall === "grün" ? [] : q.hints,
    note: q.accepted && q.overall === "rot" ? ACCEPTED_NOTE : null,
  };
}
