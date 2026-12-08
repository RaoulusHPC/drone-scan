// SPDX-License-Identifier: AGPL-3.0-or-later
// Scan overview (KAN-55, US-040) against an in-memory fake of GET/PATCH/DELETE /api/scans.
// Synthetic data only (CLAUDE.md rule 3); the real server is covered by tests/test_server_scans.py.
import { type Page, expect, test } from "@playwright/test";
import type { ScanSummary } from "../src/scans-view";

function fixtures(): ScanSummary[] {
  return [
    { id: "buero-og", name: "Büro OG", created: "2026-12-04T09:15:00Z", flights: 2, notes: "", status: "ready", size_bytes: 2_400_000_000 },
    { id: "wohnung-eg", name: "Wohnung EG", created: "2026-12-01T16:00:00Z", flights: 0, notes: "Schlüssel beim Hausmeister", status: "empty", size_bytes: 4_000 },
  ];
}

/** Serves the scans; ``busy`` ids answer DELETE with 409 like a running job. Returns the requests. */
async function serve(page: Page, scans: ScanSummary[], busy: string[] = []): Promise<string[]> {
  const log: string[] = [];
  await page.route("**/api/scans**", async (route) => {
    const request = route.request();
    const id = decodeURIComponent(new URL(request.url()).pathname.split("/")[3] ?? "");
    log.push(`${request.method()} ${id}`.trim());
    const json = (status: number, body: unknown) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    const index = scans.findIndex((scan) => scan.id === id);
    if (request.method() === "GET" && !id) return json(200, scans);
    if (index < 0) return json(404, { code: "server.scan_not_found", cause: "Den angefragten Scan gibt es im Workspace nicht.", hints: [] });
    if (request.method() === "PATCH") {
      const changes = request.postDataJSON() as { name?: string; notes?: string };
      const scan = scans[index] as ScanSummary;
      scans[index] = { ...scan, name: changes.name?.trim() ?? scan.name, notes: changes.notes?.trim() ?? scan.notes };
      return json(200, scans[index]);
    }
    if (request.method() === "DELETE") {
      if (busy.includes(id)) {
        return json(409, {
          code: "server.job_conflict",
          cause: "Für diesen Scan wartet oder läuft bereits ein Job.",
          hints: ["Abhilfe: den laufenden Job abwarten oder abbrechen."],
        });
      }
      const [removed] = scans.splice(index, 1);
      return json(200, {
        deletion_id: "4f2a9c",
        deleted_at: "2026-12-08T10:00:00Z",
        source: "api",
        files: 42,
        bytes: removed?.size_bytes ?? 0,
        jobs_removed: 1,
        complete: true,
      });
    }
    return json(405, {});
  });
  return log;
}

test("lists the scans with name, date, status, size and notes (AC 1)", async ({ page }) => {
  /** Given two scans, When the overview opens, Then each shows name, date, status, flights, size, notes
   *  and only the ready one offers the walkthrough. */
  await serve(page, fixtures());
  await page.goto("./scans.html");

  const cards = page.locator(".scan-card");
  await expect(cards.locator("h2")).toHaveText(["Büro OG", "Wohnung EG"]);
  const office = page.locator('li[data-scan="buero-og"]');
  await expect(office.locator(".badge")).toHaveText("Begehung bereit");
  await expect(office.locator(".scan-meta")).toContainText("2 Flüge");
  await expect(office.locator(".scan-meta")).toContainText("2,24 GB");
  await expect(office.locator(".scan-meta")).toContainText("2026");
  await expect(office.getByRole("link", { name: "Begehung öffnen" })).toHaveAttribute("href", /scene=%2Fapi%2Fscans%2Fbuero-og%2F/);
  const flat = page.locator('li[data-scan="wohnung-eg"]');
  await expect(flat.locator(".badge")).toHaveText("Kein Video");
  await expect(flat.locator(".notes-preview")).toHaveText("Schlüssel beim Hausmeister");
  await expect(flat.getByRole("link", { name: "Begehung öffnen" })).toHaveCount(0);
  await expect(flat.getByRole("link", { name: "Video hochladen" })).toHaveAttribute("href", "./upload.html?scan=wohnung-eg");
  await expect(page.locator("#scans-total")).toHaveText("2 Scans · 2,24 GB belegt");
});

test("offers the last model while the scan is recomputed (KAN-91 AC 1, 3)", async ({ page }) => {
  /** Given a running scan with a published model, a ready one and a running one without a model,
   *  When the overview opens, Then the first offers "Letzten Stand öffnen" with its date and a note,
   *  the ready one opens its published version and the last one offers no walkthrough. */
  const model = { version: "v20261204T204000000000Z-0123abcd", finished: "2026-12-04T20:40:00Z" };
  await serve(page, [
    { id: "haus", name: "Haus", created: "2026-12-04T09:00:00Z", flights: 2, notes: "", status: "running", size_bytes: 9_000_000, model },
    { id: "buero", name: "Büro", created: "2026-12-03T09:00:00Z", flights: 1, notes: "", status: "ready", size_bytes: 9_000_000, model },
    { id: "neu", name: "Neu", created: "2026-12-02T09:00:00Z", flights: 1, notes: "", status: "running", size_bytes: 9_000_000, model: null },
  ]);
  await page.goto("./scans.html");

  const house = page.locator('li[data-scan="haus"]');
  await expect(house.locator(".badge")).toHaveText("Wird verarbeitet");
  await expect(house.locator(".model-note")).toHaveText(/^Stand vom .*2026, \d\d:\d\d · Ein neues Modell wird berechnet\.$/);
  const last = house.getByRole("link", { name: "Letzten Stand öffnen" });
  await expect(last).toHaveAttribute("href", /scene=%2Fapi%2Fscans%2Fhaus%2Fmodel%2Fv20261204T204000000000Z-0123abcd%2Fscene.spz/);
  await expect(last).toHaveAttribute("href", /asof=2026-12-04T20%3A40%3A00Z&state=running/);
  await expect(house.getByRole("link", { name: "Fortschritt ansehen" })).toBeVisible();

  const office = page.locator('li[data-scan="buero"]');
  await expect(office.getByRole("link", { name: "Begehung öffnen" })).toHaveAttribute("href", /%2Fmodel%2Fv20261204T204000000000Z-0123abcd%2Fscene.spz&quality=[^&]*quality.json$/);
  await expect(office.locator(".model-note")).toBeHidden();
  await expect(office.getByRole("link", { name: "Letzten Stand öffnen" })).toHaveCount(0);

  const fresh = page.locator('li[data-scan="neu"]');
  await expect(fresh.getByRole("link", { name: /Begehung öffnen|Letzten Stand öffnen/ })).toHaveCount(0);
  await expect(fresh.locator(".model-note")).toBeHidden();
});

test("renames a scan and edits its notes (AC 1)", async ({ page }) => {
  /** Given a scan, When name and notes are changed and saved, Then the card shows both and only PATCH was sent. */
  const log = await serve(page, fixtures());
  await page.goto("./scans.html");
  const flat = page.locator('li[data-scan="wohnung-eg"]');

  await flat.getByText("Umbenennen / Notizen").click();
  await flat.getByLabel("Name").fill("Familie Muster");
  await flat.getByLabel("Notizen").fill("Besichtigung Freitag 10 Uhr");
  await flat.getByRole("button", { name: "Speichern" }).click();

  await expect(flat.locator("h2")).toHaveText("Familie Muster");
  await expect(flat.locator(".notes-preview")).toHaveText("Besichtigung Freitag 10 Uhr");
  await expect(flat.locator(".save-state")).toHaveText("Gespeichert.");
  expect(log).toEqual(["GET", "PATCH wohnung-eg"]);

  await flat.getByLabel("Name").fill("  ");
  await flat.getByRole("button", { name: "Speichern" }).click();
  await expect(flat.locator(".save-state")).toHaveText("Der Name darf nicht leer sein.");
  expect(log).toHaveLength(2);
});

test("deletes a scan only after the confirmation with its name (AC 2, KAN-63)", async ({ page }) => {
  /** Given two scans, When delete is cancelled in the dialog, Then nothing is sent;
   *  When a wrong name is typed, Then the delete button stays disabled;
   *  When the exact name is typed and confirmed, Then the scan disappears and the deletion log id is shown. */
  const log = await serve(page, fixtures());
  await page.goto("./scans.html");
  const office = page.locator('li[data-scan="buero-og"]');
  const confirm = page.getByRole("button", { name: "Endgültig löschen" });

  await office.getByRole("button", { name: "Löschen" }).click();
  await expect(page.locator("#delete-dialog")).toBeVisible();
  await expect(page.locator("#delete-text")).toContainText("„Büro OG“");
  await expect(page.locator("#delete-dialog")).toContainText("Job-Historie");
  await page.getByRole("button", { name: "Abbrechen" }).click();
  await expect(page.locator("#delete-dialog")).toBeHidden();
  await expect(page.locator(".scan-card")).toHaveCount(2);
  expect(log).toEqual(["GET"]);

  await office.getByRole("button", { name: "Löschen" }).click();
  await expect(confirm).toBeDisabled();
  await page.getByLabel("Zur Bestätigung den Namen des Scans eingeben").fill("Büro");
  await expect(confirm).toBeDisabled();
  await page.getByLabel("Zur Bestätigung den Namen des Scans eingeben").fill("Büro OG");
  await expect(confirm).toBeEnabled();
  await confirm.click();

  await expect(page.locator(".scan-card h2")).toHaveText(["Wohnung EG"]);
  await expect(page.locator("#scans-total")).toHaveText("1 Scan · 4 kB belegt");
  await expect(page.locator("#scans-notice")).toContainText("„Büro OG“ wurde endgültig gelöscht (42 Dateien");
  await expect(page.locator("#scans-notice")).toContainText("Löschprotokoll: 4f2a9c");
  expect(log).toEqual(["GET", "DELETE buero-og"]);
});

test("offers no deletion while a job of the scan runs (KAN-63)", async ({ page }) => {
  /** Given a scan whose job runs, Then its delete button is disabled with the remedy as tooltip. */
  const scans = fixtures();
  Object.assign(scans[0] as ScanSummary, { status: "running" });
  await serve(page, scans);
  await page.goto("./scans.html");

  const remove = page.locator(`li[data-scan="${(scans[0] as ScanSummary).id}"]`).getByRole("button", { name: "Löschen" });
  await expect(remove).toBeDisabled();
  await expect(remove).toHaveAttribute("title", /Verarbeitung abwarten oder abbrechen/);
});

test("explains why a scan with a running job cannot be deleted (AC 2)", async ({ page }) => {
  /** Given a scan whose job runs, When deletion is confirmed, Then the server's cause and remedy are shown
   *  and the scan stays in the list. */
  await serve(page, fixtures(), ["buero-og"]);
  await page.goto("./scans.html");

  await page.locator('li[data-scan="buero-og"]').getByRole("button", { name: "Löschen" }).click();
  await page.getByLabel("Zur Bestätigung den Namen des Scans eingeben").fill("Büro OG");
  await page.getByRole("button", { name: "Endgültig löschen" }).click();

  await expect(page.locator("#scans-error-text")).toHaveText("Für diesen Scan wartet oder läuft bereits ein Job.");
  await expect(page.locator("#scans-error-hints li")).toHaveText(["Abhilfe: den laufenden Job abwarten oder abbrechen."]);
  await expect(page.locator(".scan-card")).toHaveCount(2);
});

test("shows an empty list and an unreachable server with a remedy", async ({ page }) => {
  /** Given no scans, Then the empty hint appears; Given no server, Then the remedy appears. */
  await serve(page, []);
  await page.goto("./scans.html");
  await expect(page.locator("#scans-empty")).toBeVisible();

  await page.unroute("**/api/scans**");
  await page.route("**/api/scans**", (route) => route.abort("connectionrefused"));
  await page.reload();
  await expect(page.locator("#scans-error-text")).toContainText("drone-scan serve");
});

/** Flights of ``buero-og`` (KAN-83): GET lists them, DELETE removes one like the server does
 *  (the scan then has fewer flights and is no longer ready). ``busy`` answers 409. */
async function serveFlights(page: Page, scans: ScanSummary[], log: string[], busy = false): Promise<void> {
  const flights = [
    { id: "f01", source_name: "flug1.mp4", duration_s: 65, added: "2026-12-04T09:00:00Z" },
    { id: "f02", source_name: "flug2.mp4", duration_s: 120, added: "2026-12-04T09:30:00Z" },
  ];
  await page.route("**/api/scans/buero-og/flights**", (route) => {
    const request = route.request();
    const flight = new URL(request.url()).pathname.split("/")[5] ?? "";
    log.push(`${request.method()} flights ${flight}`.trim());
    const json = (status: number, body: unknown) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (request.method() === "GET") return json(200, flights);
    if (busy) {
      return json(409, { code: "server.job_conflict", cause: "Für diesen Scan wartet oder läuft bereits ein Job.", hints: ["Abhilfe: den laufenden Job abwarten oder abbrechen."] });
    }
    const index = flights.findIndex((f) => f.id === flight);
    if (index < 0) return json(404, { code: "server.flight_not_found", cause: "Den angefragten Flug gibt es nicht.", hints: [] });
    flights.splice(index, 1);
    const scan = scans.find((s) => s.id === "buero-og") as ScanSummary;
    Object.assign(scan, { flights: flights.length, status: flights.length ? "uploaded" : "empty", size_bytes: 1_000_000_000 });
    return route.fulfill({ status: 204 });
  });
}

test("removes one flight after the confirmation and shows the changed scan (KAN-83)", async ({ page }) => {
  /** Given a scan with two flights, When "Flug entfernen" is cancelled, Then nothing is sent;
   *  When it is confirmed, Then DELETE is sent for that flight only and the card shows 1 flight,
   *  status "Noch nicht verarbeitet" and the other flight. */
  const scans = fixtures();
  const log = await serve(page, scans);
  await serveFlights(page, scans, log);
  await page.goto("./scans.html");
  const office = page.locator('li[data-scan="buero-og"]');

  await office.getByText("Videos verwalten").click();
  await expect(office.locator(".flight-list li")).toHaveText([/flug1\.mp4 · 1:05 min/, /flug2\.mp4 · 2:00 min/]);
  await office.locator('li[data-flight="f01"]').getByRole("button", { name: "Flug entfernen" }).click();
  await expect(page.locator("#flight-text")).toContainText("flug1.mp4 · 1:05 min");
  await expect(page.locator("#flight-text")).toContainText("Danach bleibt 1 Flug im Scan.");
  await page.locator("#flight-cancel").click();
  expect(log.filter((l) => l.startsWith("DELETE"))).toEqual([]);

  await office.locator('li[data-flight="f01"]').getByRole("button", { name: "Flug entfernen" }).click();
  await page.locator("#flight-confirm").click();

  await expect(office.locator(".badge")).toHaveText("Noch nicht verarbeitet");
  await expect(office.locator(".scan-meta")).toContainText("1 Flug");
  await expect(office.locator(".flight-list li")).toHaveText([/flug2\.mp4/]);
  expect(log.filter((l) => l.startsWith("DELETE"))).toEqual(["DELETE flights f01"]);
  await expect(page.locator("footer #source-link")).toBeVisible(); // source notice (KAN-74) stays
});

test("explains why a flight cannot be removed while a job runs (KAN-83)", async ({ page }) => {
  /** Given a scan with a running job (server answers 409), When the removal is confirmed, Then cause and
   *  remedy are shown and both flights stay listed. */
  const scans = fixtures();
  const log = await serve(page, scans);
  await serveFlights(page, scans, log, true);
  await page.goto("./scans.html");
  const office = page.locator('li[data-scan="buero-og"]');

  await office.getByText("Videos verwalten").click();
  await office.locator('li[data-flight="f02"]').getByRole("button", { name: "Flug entfernen" }).click();
  await page.locator("#flight-confirm").click();

  await expect(page.locator("#scans-error-text")).toHaveText("Für diesen Scan wartet oder läuft bereits ein Job.");
  await expect(page.locator("#scans-error-hints li")).toHaveText(["Abhilfe: den laufenden Job abwarten oder abbrechen."]);
  await expect(office.locator(".flight-list li")).toHaveCount(2);
});

/** Cleanup of ``buero-og`` (KAN-64): GET is the dry run, POST cleans like the server (smaller
 *  size, nothing left). ``busy`` answers POST with 409. */
async function serveCleanup(page: Page, scans: ScanSummary[], log: string[], busy = false): Promise<void> {
  const GB = 1024 ** 3;
  let freed = false;
  await page.route("**/api/scans/buero-og/cleanup", (route) => {
    const request = route.request();
    log.push(`${request.method()} cleanup`);
    const json = (status: number, body: unknown) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    const scan = scans.find((s) => s.id === "buero-og") as ScanSummary;
    const areas = freed ? {} : { ingest: 1.2 * GB, sfm: 0.1 * GB };
    const amount = freed ? 0 : 1.3 * GB;
    if (request.method() === "GET") return json(200, { freed_bytes: amount, areas, size_bytes: scan.size_bytes, dry_run: true });
    if (busy) {
      return json(409, { code: "server.job_conflict", cause: "Für diesen Scan wartet oder läuft bereits ein Job.", hints: ["Abhilfe: den laufenden Job abwarten oder abbrechen."] });
    }
    freed = true;
    scan.size_bytes -= amount;
    return json(200, { freed_bytes: amount, areas, size_bytes: scan.size_bytes, dry_run: false });
  });
}

test("shows space and consequence first, then cleans and shows the freed space (KAN-64)", async ({ page }) => {
  /** Given a processed scan, When "Speicher aufräumen" opens, Then the dry run shows the space per area;
   *  When the cleanup is cancelled, Then nothing is sent; When it is confirmed, Then POST is sent once,
   *  the card shows the freed space, the smaller size and still "Begehung bereit". */
  const scans = [{ ...fixtures()[0], size_bytes: 3 * 1024 ** 3 } as ScanSummary];
  const log = await serve(page, scans);
  await serveCleanup(page, scans, log);
  await page.goto("./scans.html");
  const office = page.locator('li[data-scan="buero-og"]');

  await office.getByText("Speicher aufräumen").click();
  await expect(office.locator(".cleanup-plan")).toHaveText("Frei würden 1,30 GB (Einzelbilder 1,20 GB · COLMAP-Datenbank 102,4 MB).");
  await office.getByRole("button", { name: "Zwischenstände löschen" }).click();
  await expect(page.locator("#cleanup-text")).toContainText("Frei würden 1,30 GB");
  await expect(page.locator("#cleanup-consequence")).toContainText("rechnet alle Stufen neu");
  await page.locator("#cleanup-cancel").click();
  expect(log.filter((l) => l.startsWith("POST"))).toEqual([]);

  await office.getByRole("button", { name: "Zwischenstände löschen" }).click();
  await page.locator("#cleanup-confirm").click();

  await expect(office.locator(".cleanup-result")).toHaveText("1,30 GB freigegeben, der Scan belegt jetzt 1,70 GB.");
  await expect(office.locator(".scan-meta")).toContainText("1,70 GB");
  await expect(office.locator(".badge").first()).toHaveText("Begehung bereit");
  await expect(office.locator(".cleanup-plan")).toHaveText("Keine Zwischenstände vorhanden.");
  await expect(office.getByRole("button", { name: "Zwischenstände löschen" })).toBeHidden();
  expect(log.filter((l) => l.startsWith("POST"))).toEqual(["POST cleanup"]);
});

test("explains why the cleanup is refused while a job runs (KAN-64)", async ({ page }) => {
  /** Given a scan whose job started meanwhile (server answers 409), When the cleanup is confirmed,
   *  Then cause and remedy are shown. */
  const scans = fixtures();
  const log = await serve(page, scans);
  await serveCleanup(page, scans, log, true);
  await page.goto("./scans.html");
  const office = page.locator('li[data-scan="buero-og"]');

  await office.getByText("Speicher aufräumen").click();
  await office.getByRole("button", { name: "Zwischenstände löschen" }).click();
  await page.locator("#cleanup-confirm").click();

  await expect(page.locator("#scans-error-text")).toHaveText("Für diesen Scan wartet oder läuft bereits ein Job.");
  await expect(page.locator("#scans-error-hints li")).toHaveText(["Abhilfe: den laufenden Job abwarten oder abbrechen."]);
});
