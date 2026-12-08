// SPDX-License-Identifier: AGPL-3.0-or-later
// Pure helpers of the scan overview (KAN-55): status texts, dates, sizes and the links to the
// walkthrough and the upload page. The DOM part lives in src/scans.ts.

import type { PublishedModel } from "./model-view";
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
  /** Last successfully computed model (KAN-91); stays while the scan is recomputed. */
  model?: PublishedModel | null;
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

/** Viewer page with the scene and quality report of ``scanId`` straight from the stage results
 *  (fallback for a server without published models; see modelHref). */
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

// --- removing one flight (KAN-83) -------------------------------------------------------

/** One entry of GET /api/scans/{id}/flights (the fields the UI shows). */
export interface FlightSummary {
  id: string;
  source_name: string;
  duration_s: number;
  added: string;
}

/** "1:05 min" for 65 s. */
export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")} min`;
}

/** "flug1.mp4 · 1:05 min"; the file name is the one the user uploaded. */
export function flightLabel(flight: FlightSummary): string {
  return `${flight.source_name} · ${formatDuration(flight.duration_s)}`;
}

/** DELETE target of one flight; both ids are encoded (the server accepts only f<digits>). */
export function flightUrl(scanId: string, flightId: string): string {
  return `/api/scans/${encodeURIComponent(scanId)}/flights/${encodeURIComponent(flightId)}`;
}

/** A job reads the flight list while it waits or runs; the server refuses (409) then. */
export function canRemoveFlight(status: ScanStatus): boolean {
  return status !== "queued" && status !== "running";
}

/** Confirmation text; says what goes and what stays. */
export function removeFlightText(flight: FlightSummary, remaining: number): string {
  const rest =
    remaining === 0
      ? "Danach hat der Scan kein Video mehr."
      : remaining === 1
        ? "Danach bleibt 1 Flug im Scan."
        : `Danach bleiben ${remaining} Flüge im Scan.`;
  return `„${flightLabel(flight)}“ wird entfernt. ${rest}`;
}

/** The flight added last (the one a pilot usually replaces); undefined without flights. */
export function newestFlight(flights: readonly FlightSummary[]): FlightSummary | undefined {
  return flights.reduce<FlightSummary | undefined>(
    (best, flight) => (best === undefined || Date.parse(flight.added) >= Date.parse(best.added) ? flight : best),
    undefined,
  );
}

// --- storage cleanup (KAN-64) -----------------------------------------------------------

export type CleanupArea = "ingest" | "sfm" | "recon";

/** Answer of GET (dry run) and POST /api/scans/{id}/cleanup. */
export interface CleanupResult {
  freed_bytes: number;
  areas: Partial<Record<CleanupArea, number>>;
  size_bytes: number;
  dry_run: boolean;
}

const AREA_TEXT: Record<CleanupArea, string> = {
  ingest: "Einzelbilder",
  sfm: "COLMAP-Datenbank",
  recon: "Trainingsdaten und unkomprimierte Szene (PLY)",
};

/** Same rule as flights: a waiting or running job uses the intermediate results (409). */
export const canClean = canRemoveFlight;

/** "Einzelbilder 1,70 GB · COLMAP-Datenbank 120,0 MB" in pipeline order. */
export function areasText(result: CleanupResult): string {
  return (Object.keys(AREA_TEXT) as CleanupArea[])
    .filter((area) => (result.areas[area] ?? 0) > 0)
    .map((area) => `${AREA_TEXT[area]} ${formatSize(result.areas[area] ?? 0)}`)
    .join(" · ");
}

/** What the dry run found, said before the confirmation (PM, KAN-64): space and consequence. */
export function cleanupPlanText(plan: CleanupResult): string {
  if (plan.freed_bytes === 0) return "Keine Zwischenstände vorhanden.";
  return `Frei würden ${formatSize(plan.freed_bytes)} (${areasText(plan)}).`;
}

export const CLEANUP_CONSEQUENCE =
  "Videos, Kameraposen, Berichte und die Begehung bleiben; die unkomprimierte Szene (PLY) wird gelöscht. Eine spätere Verarbeitung rechnet alle Stufen neu und dauert dadurch länger.";

/** Result line after the cleanup. */
export function cleanedText(result: CleanupResult): string {
  return `${formatSize(result.freed_bytes)} freigegeben, der Scan belegt jetzt ${formatSize(result.size_bytes)}.`;
}

// --- complete deletion (KAN-63, US-048) --------------------------------------------------

/** Answer of DELETE /api/scans/{id}: the entry of the deletion log (no names or paths). */
export interface DeletionRecord {
  deletion_id: string;
  deleted_at: string;
  source: "api" | "cli" | "purge";
  files: number;
  bytes: number;
  jobs_removed: number;
  complete: boolean;
}

/** Same rule as flights: the server refuses (409) while a job waits or runs. */
export const canDelete = canRemoveFlight;

export const DELETE_BUSY_HINT = "Während der Verarbeitung nicht möglich. Abhilfe: Verarbeitung abwarten oder abbrechen.";

/** Explicit confirmation: the typed name must equal the scan name (spaces around ignored). */
export function deleteConfirmed(typed: string, name: string): boolean {
  return typed.trim() === name.trim() && name.trim() !== "";
}

/** Notice after the deletion; the id lets the user find the entry in deletions.jsonl. */
export function deletedText(name: string, record: DeletionRecord): string {
  const files = record.files === 1 ? "1 Datei" : `${record.files} Dateien`;
  return `„${name}“ wurde endgültig gelöscht (${files}, ${formatSize(record.bytes)}). Löschprotokoll: ${record.deletion_id}`;
}
