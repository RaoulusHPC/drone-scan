// SPDX-License-Identifier: AGPL-3.0-or-later
// Scan overview helpers (KAN-55, US-040 AC 1): status texts, date, size, links.
import { describe, expect, it } from "vitest";
import { parseParams } from "../src/params";
import {
  type CleanupResult,
  type FlightSummary,
  type ScanStatus,
  type ScanSummary,
  areasText,
  type DeletionRecord,
  canClean,
  canDelete,
  canRemoveFlight,
  deleteConfirmed,
  deletedText,
  cleanedText,
  cleanupPlanText,
  flightLabel,
  flightUrl,
  flightsText,
  formatDate,
  formatDuration,
  newestFlight,
  removeFlightText,
  formatSize,
  statusText,
  statusTone,
  totalText,
  uploadHref,
  walkthroughHref,
} from "../src/scans-view";

const ALL: ScanStatus[] = ["empty", "uploaded", "queued", "running", "failed", "cancelled", "interrupted", "ready"];

describe("status", () => {
  it("has a German text for every status of the API", () => {
    const texts = ALL.map(statusText);
    expect(new Set(texts).size).toBe(ALL.length);
    for (const text of texts) expect(text).toMatch(/^[A-ZÄÖÜ]/);
    expect(statusText("ready")).toBe("Begehung bereit");
  });

  it("groups the status into tones", () => {
    expect(ALL.map(statusTone)).toEqual(["idle", "idle", "busy", "busy", "error", "error", "error", "ok"]);
  });
});

describe("formatting", () => {
  it("shows the creation date in German local time", () => {
    expect(formatDate("2026-12-04T20:40:00Z", "Europe/Berlin")).toBe("04.12.2026, 21:40");
    expect(formatDate("kein Datum")).toBe("–");
  });

  it("shows small scans in kB and large ones in MB/GB", () => {
    expect(formatSize(0)).toBe("1 kB");
    expect(formatSize(5_300)).toBe("6 kB");
    expect(formatSize(250_000_000)).toMatch(/MB$/);
    expect(formatSize(4_500_000_000)).toMatch(/GB$/);
  });

  it("counts flights and sums the disk usage", () => {
    expect([flightsText(0), flightsText(1), flightsText(3)]).toEqual(["0 Flüge", "1 Flug", "3 Flüge"]);
    const scan = (size_bytes: number): ScanSummary => ({
      id: "a",
      name: "A",
      created: "2026-12-04T20:40:00Z",
      flights: 1,
      notes: "",
      status: "ready",
      size_bytes,
    });
    expect(totalText([scan(2_000), scan(3_000)])).toBe("2 Scans · 5 kB belegt");
  });
});

describe("links", () => {
  it("opens the walkthrough with the scene and quality report of the API (same origin)", () => {
    const href = walkthroughHref("haus-eg");
    const page = new URL(href, "http://127.0.0.1:5173/scans.html");
    const params = parseParams(page.search, page.href);
    expect(params.scene).toBe("/api/scans/haus-eg/results/compress/files/scene.spz");
    expect(params.quality).toBe("/api/scans/haus-eg/results/ingest");
    expect(params.sceneGiven).toBe(true);
    expect(params.foreignUrl).toBe(false);
  });

  it("preselects the scan on the upload page", () => {
    expect(uploadHref("haus-eg")).toBe("./upload.html?scan=haus-eg");
  });
});

describe("removing a flight (KAN-83)", () => {
  const flight = (id: string, added: string, name = `${id}.mp4`, duration = 65): FlightSummary => ({ id, source_name: name, duration_s: duration, added });

  it("labels a flight with file name and duration", () => {
    expect(flightLabel(flight("f01", "2026-12-04T09:00:00Z", "flug1.mp4", 65))).toBe("flug1.mp4 · 1:05 min");
    expect(formatDuration(0)).toBe("0:00 min");
    expect(formatDuration(599.6)).toBe("10:00 min");
  });

  it("encodes the ids of the DELETE target", () => {
    expect(flightUrl("haus-1", "f02")).toBe("/api/scans/haus-1/flights/f02");
    expect(flightUrl("a/b", "f01/../x")).toBe("/api/scans/a%2Fb/flights/f01%2F..%2Fx");
  });

  it("allows removal only while no job waits or runs", () => {
    expect(ALL.filter(canRemoveFlight)).toEqual(["empty", "uploaded", "failed", "cancelled", "interrupted", "ready"]);
  });

  it("names what goes and what stays in the confirmation", () => {
    const f = flight("f01", "2026-12-04T09:00:00Z", "flug1.mp4");
    expect(removeFlightText(f, 0)).toBe("„flug1.mp4 · 1:05 min“ wird entfernt. Danach hat der Scan kein Video mehr.");
    expect(removeFlightText(f, 1)).toContain("Danach bleibt 1 Flug im Scan.");
    expect(removeFlightText(f, 3)).toContain("Danach bleiben 3 Flüge im Scan.");
  });

  it("picks the newest flight", () => {
    expect(newestFlight([])).toBeUndefined();
    const list = [flight("f01", "2026-12-04T09:00:00Z"), flight("f02", "2026-12-04T10:00:00Z"), flight("f03", "2026-12-04T09:30:00Z")];
    expect(newestFlight(list)?.id).toBe("f02");
  });
});

describe("storage cleanup (KAN-64)", () => {
  const GB = 1024 ** 3;
  const plan: CleanupResult = {
    freed_bytes: 1.5 * GB,
    areas: { recon: 0.25 * GB, ingest: 1.2 * GB, sfm: 0.05 * GB },
    size_bytes: 3 * GB,
    dry_run: true,
  };

  it("says the space per area in pipeline order before the confirmation (AC 2)", () => {
    expect(areasText(plan)).toBe("Einzelbilder 1,20 GB · COLMAP-Datenbank 51,2 MB · Trainingsdaten und unkomprimierte Szene (PLY) 256,0 MB");
    expect(cleanupPlanText(plan)).toBe(`Frei würden 1,50 GB (${areasText(plan)}).`);
  });

  it("says when there is nothing to remove", () => {
    expect(cleanupPlanText({ freed_bytes: 0, areas: {}, size_bytes: 4000, dry_run: true })).toBe("Keine Zwischenstände vorhanden.");
  });

  it("shows the freed space and the new size afterwards (AC 2)", () => {
    expect(cleanedText({ ...plan, size_bytes: 1.5 * GB, dry_run: false })).toBe("1,50 GB freigegeben, der Scan belegt jetzt 1,50 GB.");
  });

  it("allows the cleanup only while no job waits or runs", () => {
    expect(ALL.filter(canClean)).toEqual(ALL.filter(canRemoveFlight));
    expect(canClean("running")).toBe(false);
  });
});

describe("complete deletion (KAN-63)", () => {
  it("is confirmed only by the exact scan name", () => {
    expect(deleteConfirmed("Büro OG", "Büro OG")).toBe(true);
    expect(deleteConfirmed("  Büro OG ", "Büro OG")).toBe(true);
    expect(deleteConfirmed("büro og", "Büro OG")).toBe(false);
    expect(deleteConfirmed("Büro", "Büro OG")).toBe(false);
    expect(deleteConfirmed("", "")).toBe(false);
  });

  it("is refused while a job waits or runs, like the server (409)", () => {
    expect(ALL.filter((status) => !canDelete(status))).toEqual(["queued", "running"]);
  });

  it("names the deletion log entry afterwards", () => {
    const record: DeletionRecord = {
      deletion_id: "4f2a9c",
      deleted_at: "2026-12-08T10:00:00Z",
      source: "api",
      files: 1234,
      bytes: 2.5 * 1024 ** 3,
      jobs_removed: 3,
      complete: true,
    };
    expect(deletedText("Büro OG", record)).toBe("„Büro OG“ wurde endgültig gelöscht (1234 Dateien, 2,50 GB). Löschprotokoll: 4f2a9c");
    expect(deletedText("X", { ...record, files: 1 })).toContain("(1 Datei,");
  });
});
