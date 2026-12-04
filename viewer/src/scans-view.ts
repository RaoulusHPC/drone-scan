// SPDX-License-Identifier: AGPL-3.0-or-later
// Pure helpers of the scan overview (KAN-55): status texts, dates, sizes and the links to the
// walkthrough and the upload page. The DOM part lives in src/scans.ts.

import { formatBytes } from "./upload-client";

export type ScanStatus = "empty" | "uploaded" | "queued" | "running" | "failed" | "cancelled" | "interrupted" | "ready";

/** One entry of GET /api/scans. */
export interface ScanSummary {
  id: string;
  name: string;
  created: string;
  flights: number;
  notes: string;
  status: ScanStatus;
  size_bytes: number;
}

export const NAME_MAX = 200;
export const NOTES_MAX = 4000;

const STATUS_TEXT: Record<ScanStatus, string> = {
  empty: "Kein Video",
  uploaded: "Noch nicht verarbeitet",
  queued: "Wartet auf Verarbeitung",
  running: "Wird verarbeitet",
  failed: "Fehlgeschlagen",
  cancelled: "Abgebrochen",
  interrupted: "Unterbrochen",
  ready: "Begehung bereit",
};

/** Colour class of the status badge. */
export function statusTone(status: ScanStatus): "ok" | "busy" | "error" | "idle" {
  if (status === "ready") return "ok";
  if (status === "queued" || status === "running") return "busy";
  if (status === "failed" || status === "cancelled" || status === "interrupted") return "error";
  return "idle";
}

export function statusText(status: ScanStatus): string {
  return STATUS_TEXT[status] ?? status;
}

/** Local date and time, e.g. "04.12.2026, 21:40". */
export function formatDate(iso: string, timeZone?: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "–";
  return date.toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short", ...(timeZone ? { timeZone } : {}) });
}

/** Disk usage in the units of formatBytes (1024-based); below 1 MB in kB, so an empty scan does
 *  not read "0,0 MB". */
export function formatSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.ceil(bytes / 1024)).toLocaleString("de-DE")} kB`;
  return formatBytes(bytes);
}

export function flightsText(count: number): string {
  return count === 1 ? "1 Flug" : `${count} Flüge`;
}

/** Viewer page with the scene and quality report of ``scanId`` from the API. */
export function walkthroughHref(scanId: string): string {
  const base = `/api/scans/${encodeURIComponent(scanId)}/results`;
  const params = new URLSearchParams({ scene: `${base}/compress/files/scene.spz`, quality: `${base}/ingest` });
  return `./?${params.toString()}`;
}

export function uploadHref(scanId: string): string {
  return `./upload.html?scan=${encodeURIComponent(scanId)}`;
}

/** Sum of all scans, shown under the list. */
export function totalText(scans: readonly ScanSummary[]): string {
  const bytes = scans.reduce((sum, scan) => sum + scan.size_bytes, 0);
  return `${scans.length === 1 ? "1 Scan" : `${scans.length} Scans`} · ${formatSize(bytes)} belegt`;
}
