// SPDX-License-Identifier: AGPL-3.0-or-later
// Published model of a scan (KAN-91): the last successfully computed walkthrough stays open while
// the scan is recomputed. Links to its immutable version on the server and the "Stand vom" notes
// for the scan overview, the processing page and the viewer. Pure helpers, no DOM.

/** `model` of GET /api/scans (null: never successfully computed). */
export interface PublishedModel {
  version: string;
  finished: string;
  /** Computed with the quick preview profile (KAN-100); missing on servers before KAN-100. */
  preview?: boolean;
}

/** Badge of a preview model in the overview and on the processing page (KAN-100). */
export const PREVIEW_BADGE = "Vorschau";
/** Note of a preview model in the viewer. */
export const PREVIEW_TEXT = "Vorschau: schnell berechnet, mit weniger Details als die volle Qualität.";

/** Scan states the "Stand vom" note distinguishes (subset of ScanStatus). */
export type ModelState = "ready" | "queued" | "running" | "failed" | "cancelled" | "interrupted" | "uploaded" | "empty";

/** Viewer page with the scene and quality report of one published version. ``state`` other than
 *  ready marks the model as an older one in the viewer. */
export function modelHref(scanId: string, model: PublishedModel, state: ModelState = "ready"): string {
  const base = `/api/scans/${encodeURIComponent(scanId)}/model/${encodeURIComponent(model.version)}`;
  const params = new URLSearchParams({ scene: `${base}/scene.spz`, quality: `${base}/quality.json` });
  if (state !== "ready") {
    params.set("asof", model.finished);
    params.set("state", state);
  }
  if (model.preview) params.set("preview", "1");
  return `./?${params.toString()}`;
}

/** True if the model is older than the scan: a job waits or runs, failed, or videos are newer.
 *  (Removing a flight drops the model on the server; an empty scan never shows one.) */
export function isOlderModel(model: PublishedModel | null | undefined, state: ModelState): model is PublishedModel {
  return Boolean(model) && state !== "ready" && state !== "empty";
}

/** "Stand vom 04.12.2026, 21:40". */
export function asOfText(finished: string, timeZone?: string): string {
  const date = new Date(finished);
  if (Number.isNaN(date.getTime())) return "Älterer Stand";
  const text = date.toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short", ...(timeZone ? { timeZone } : {}) });
  return `Stand vom ${text}`;
}

/** Why the shown model is not the newest. */
export function modelNote(state: string): string {
  if (state === "queued" || state === "running") return "Ein neues Modell wird berechnet.";
  if (state === "failed" || state === "cancelled" || state === "interrupted") {
    return "Die letzte Neuberechnung ist nicht fertig geworden.";
  }
  return "Neuere Videos sind darin noch nicht enthalten.";
}

/** One line for the overview, the processing page and the viewer. */
export function olderModelText(finished: string, state: string, timeZone?: string): string {
  return `${asOfText(finished, timeZone)} · ${modelNote(state)}`;
}

/** The note of the viewer: preview mark and/or the "Stand vom" of an older model; null: none. */
export function viewerNote(asOf: string | null, state: string, preview: boolean, timeZone?: string): string | null {
  if (asOf) return `${preview ? `${PREVIEW_BADGE} · ` : ""}${olderModelText(asOf, state, timeZone)}`;
  return preview ? PREVIEW_TEXT : null;
}

/** Badge text next to the scan status in the overview; null for a full model or none. */
export function modelBadge(model: PublishedModel | null | undefined): string | null {
  return model?.preview ? PREVIEW_BADGE : null;
}
