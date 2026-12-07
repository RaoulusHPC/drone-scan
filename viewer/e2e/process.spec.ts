// SPDX-License-Identifier: AGPL-3.0-or-later
// One-tap pipeline (KAN-53, US-038) against a fake of the job API. The event sequences follow what
// `drone-scan serve` sends with tests/fake_stage.py (tests/test_server.py checks the real stream):
// job queued, job running, per stage running (with remaining_s) and its result, final job event;
// a resumed job replays its earlier events first. Synthetic data only (CLAUDE.md rule 3).
import { type Page, type Route, expect, test } from "@playwright/test";
import type { Job, JobEvent } from "../src/process-view";
import type { PublishedModel } from "../src/model-view";
import type { ScanSummary } from "../src/scans-view";

const SCAN: ScanSummary = {
  id: "wohnung-eg",
  name: "Wohnung EG",
  created: "2026-12-04T09:15:00Z",
  flights: 1,
  notes: "",
  status: "uploaded",
  size_bytes: 120_000_000,
};
const STAGES = ["ingest", "sfm", "recon", "compress"];
const HINTS_RED = ["Abhilfe: Licht einschalten und langsamer fliegen (≤ 0,5 m/s)."];

type Light = "grün" | "rot";

class FakeJobs {
  job: Job;
  events: Omit<JobEvent, "seq">[] = [];
  /** The first stream answer ends after this many events; the rest follows on the reconnect
   *  (Last-Event-ID) once ``gate`` resolves. Tests look at the running state in between. */
  cut: number | null = null;
  gate: Promise<void> | null = null;
  light: Light = "grün";
  scan: ScanSummary = { ...SCAN };
  /** Jobs of the scan before the page opens (newest first). */
  history: Job[] = [];
  flights: { id: string; added: string; source_name: string; duration_s: number }[] = [
    { id: "f01", added: "2026-12-04T09:20:00Z", source_name: "flug1.mp4", duration_s: 90 },
  ];
  /** Answer of GET …/events; 200 serves the events, anything else refuses the stream. */
  eventsStatus = 200;
  ingestDone = false;
  /** Answer of GET /api/scans/{id}/model (KAN-91); null: 404. */
  model: PublishedModel | null = null;
  /** The red ampel was accepted ("Trotzdem verarbeiten", KAN-99). */
  accepted = false;
  /** Bodies of POST /api/jobs, in order. */
  posted: unknown[] = [];

  constructor() {
    this.job = {
      id: "job0001",
      scan_id: SCAN.id,
      stages: STAGES,
      status: "queued",
      stages_done: 0,
      current_stage: null,
      progress: 0,
      oom_retried: false,
      exit_code: null,
      error: null,
      error_code: null,
      warnings: [],
      hints: [],
      finished: null,
    };
  }

  private base(type: "job" | "stage"): Omit<JobEvent, "seq"> {
    const j = this.job;
    return {
      job_id: j.id,
      type,
      status: j.status,
      stage: j.current_stage,
      stage_status: null,
      stage_index: null,
      stage_count: j.stages.length,
      percent: j.progress,
      warnings: [],
      hints: [],
      error: null,
      error_code: null,
      at: new Date().toISOString(),
    };
  }

  jobEvent(): void {
    this.events.push({ ...this.base("job"), warnings: [...this.job.warnings], hints: [...this.job.hints], error: this.job.error, error_code: this.job.error_code });
  }

  stage(index: number, status: NonNullable<JobEvent["stage_status"]>, remaining_s?: number): void {
    this.job.current_stage = STAGES[index] ?? null;
    if (status === "ok") {
      this.job.stages_done = index + 1;
      this.job.progress = (100 * (index + 1)) / STAGES.length;
      if (index === 0) this.ingestDone = true;
    }
    const event = { ...this.base("stage"), stage_status: status, stage_index: index };
    this.events.push(remaining_s === undefined ? event : { ...event, remaining_s });
  }

  run(from: number, to: number): void {
    for (let i = from; i < to; i++) {
      this.stage(i, "running", 3000 - i * 600);
      this.stage(i, "ok");
    }
  }

  end(status: Job["status"], extra: Partial<Job> = {}): void {
    Object.assign(this.job, { status, ...extra });
    if (status === "succeeded") this.job.current_stage = null;
    this.jobEvent();
  }

  sse(after: number): string {
    // retry: reconnect fast after the (gated) first part of the stream
    const lines = ["retry: 50", ""];
    const end = after === 0 && this.cut !== null ? this.cut : this.events.length;
    this.events.slice(0, end).forEach((event, i) => {
      if (i + 1 <= after) return;
      lines.push(`event: ${event.type}`, `id: ${i + 1}`, `data: ${JSON.stringify({ ...event, seq: i + 1 })}`, "");
    });
    return `${lines.join("\n")}\n`;
  }
}

async function serve(page: Page, fake: FakeJobs, onStart: (fake: FakeJobs) => void, onResume?: (fake: FakeJobs) => void): Promise<string[]> {
  const log: string[] = [];
  let streams = 0;
  const json = (route: Route, status: number, body: unknown) =>
    route.fulfill({ status, contentType: "application/json", headers: { Date: new Date().toUTCString() }, body: JSON.stringify(body) });
  await page.route("**/api/scans**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/scans") return json(route, 200, [fake.scan]);
    if (url.pathname === `/api/scans/${SCAN.id}/flights`) return json(route, 200, fake.flights);
    if (url.pathname === `/api/scans/${SCAN.id}/model` && fake.model) return json(route, 200, fake.model);
    if (url.pathname === `/api/scans/${SCAN.id}/results/ingest` && fake.ingestDone) {
      const quality = { overall: fake.light, flights: { f01: fake.light }, hints: fake.light === "rot" ? HINTS_RED : [], accepted: fake.accepted };
      const failed = fake.light === "rot" && !fake.accepted;
      return json(route, 200, { stage: "ingest", status: failed ? "quality_insufficient" : "ok", metrics: { quality } });
    }
    return json(route, 404, { code: "server.result_not_found", cause: "Für diese Stufe gibt es noch kein Ergebnis.", hints: [] });
  });
  await page.route("**/api/jobs**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    log.push(`${request.method()} ${url.pathname}`);
    if (request.method() === "GET" && url.pathname === "/api/jobs") {
      return json(route, 200, log.some((l) => l === "POST /api/jobs") ? [fake.job] : fake.history);
    }
    if (request.method() === "POST" && url.pathname === "/api/jobs") {
      fake.posted.push(request.postDataJSON());
      fake.jobEvent(); // queued
      const queued = structuredClone(fake.job);
      onStart(fake);
      return json(route, 201, queued);
    }
    if (request.method() === "POST" && url.pathname.endsWith("/resume")) {
      Object.assign(fake.job, { status: "queued", exit_code: null, error: null, error_code: null, hints: [] });
      fake.jobEvent();
      const queued = structuredClone(fake.job);
      onResume?.(fake);
      return json(route, 200, queued);
    }
    if (url.pathname.endsWith("/events")) {
      // Chromium's reconnect carries Last-Event-ID, but intercepted requests do not show it: a
      // reconnect after the cut gets what the server would send for it (the events after the cut).
      if (fake.eventsStatus !== 200) return json(route, fake.eventsStatus, { code: "server.job_not_found", cause: "Diesen Job gibt es nicht.", hints: [] });
      let after = 0;
      if (fake.cut !== null && streams++ > 0) {
        if (fake.gate) await fake.gate;
        after = fake.cut;
      }
      return route.fulfill({ status: 200, contentType: "text/event-stream", body: fake.sse(after) });
    }
    return json(route, 200, fake.job);
  });
  return log;
}

test("one tap runs the pipeline with remaining time and ends with the walkthrough (AC 1, 3)", async ({ page }) => {
  /** Given an uploaded scan, When "Verarbeiten" is tapped, Then the server job is started once, the
   *  page shows the running step with a remaining time, the green ampel after ingest and finally
   *  "Begehung öffnen" with the scene of the scan. */
  const fake = new FakeJobs();
  let release = () => {};
  fake.gate = new Promise((resolve) => (release = resolve));
  const log = await serve(page, fake, (f) => {
    f.job.status = "running";
    f.jobEvent();
    f.run(0, 2);
    f.stage(2, "running", 1800);
    f.cut = f.events.length; // the rest is sent once the gate opens
    f.stage(2, "ok");
    f.run(3, 4);
    f.end("succeeded", { progress: 100, stages_done: 4 });
  });
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await expect(page.locator("#scan-name")).toHaveText("Wohnung EG");

  await page.getByRole("button", { name: "Verarbeiten" }).click();

  const steps = page.locator("#step-list li");
  await expect(steps.locator(".badge")).toHaveText(["fertig", "fertig", "läuft …", "wartet"]);
  await expect(page.locator("#quality summary")).toHaveText("Aufnahmequalität gut");
  release();
  await expect(page.getByRole("link", { name: "Begehung öffnen" })).toHaveAttribute("href", /scene=%2Fapi%2Fscans%2Fwohnung-eg%2Fresults%2Fcompress%2Ffiles%2Fscene.spz/);
  await expect(steps.locator(".badge")).toHaveText(["fertig", "fertig", "fertig", "fertig"]);
  await expect(page.locator("#job-progress")).toHaveJSProperty("value", 100);
  expect(log.filter((l) => l === "POST /api/jobs")).toHaveLength(1);
});

test("the last model stays open during the recomputation and the new one opens after it (KAN-91)", async ({ page }) => {
  /** Given a ready scan with a published model and a new video, When the recomputation runs,
   *  Then the page offers the last model with its date and the note; after success it links the
   *  new published version and the note disappears. */
  const old = { version: "v20261204T204000000000Z-0123abcd", finished: "2026-12-04T20:40:00Z" };
  const fresh = { version: "v20261206T090000000000Z-89abcdef", finished: "2026-12-06T09:00:00Z" };
  const fake = new FakeJobs();
  fake.scan = { ...SCAN, flights: 2, status: "uploaded", model: old };
  let release = () => {};
  fake.gate = new Promise((resolve) => (release = resolve));
  await serve(page, fake, (f) => {
    f.job.status = "running";
    f.jobEvent();
    f.run(0, 1);
    f.stage(1, "running", 1800);
    f.cut = f.events.length;
    f.stage(1, "ok");
    f.run(2, 4);
    f.end("succeeded", { progress: 100, stages_done: 4 });
    f.model = fresh;
  });
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await expect(page.locator("#last-model-text")).toHaveText(/^Stand vom .*2026, \d\d:\d\d · Neuere Videos sind darin noch nicht enthalten\.$/);

  await page.getByRole("button", { name: "Verarbeiten" }).click();

  await expect(page.locator("#last-model-text")).toHaveText(/· Ein neues Modell wird berechnet\.$/);
  const last = page.getByRole("link", { name: "Letzten Stand öffnen" });
  await expect(last).toHaveAttribute("href", /%2Fmodel%2Fv20261204T204000000000Z-0123abcd%2Fscene.spz.*state=running/);
  release();
  await expect(page.locator("#result-link")).toHaveAttribute("href", /%2Fmodel%2Fv20261206T090000000000Z-89abcdef%2Fscene.spz&quality=[^&]*quality.json$/);
  await expect(page.locator("#last-model")).toBeHidden();
});

test("shows the remaining time while a stage runs (AC 1)", async ({ page }) => {
  /** Given a job whose recon stage started with an estimate of 30 min, When the page follows it,
   *  Then it names the running step and shows "noch ca. 30 min". */
  const fake = new FakeJobs();
  await serve(page, fake, (f) => {
    f.job.status = "running";
    f.jobEvent();
    f.run(0, 2);
    f.stage(2, "running", 1800);
    f.cut = f.events.length;
  });
  fake.gate = new Promise(() => {}); // the stream never goes on: the job keeps running
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await page.getByRole("button", { name: "Verarbeiten" }).click();

  await expect(page.locator("#job-status")).toHaveText(/Schritt 3 von 4: 3D-Modell trainieren · 50 %/);
  await expect(page.locator("#job-remaining")).toHaveText(/noch ca\. (29|30) min/);
  await expect(page.locator('#step-list li[data-stage="recon"] .badge')).toHaveText("läuft …");
  await expect(page.getByRole("button", { name: "Abbrechen" })).toBeVisible();
});

test("exit 20 shows the cause, the hints and the way to a new video (AC 2)", async ({ page }) => {
  /** Given an ingest that ends with exit 20 (quality red), When the job ends, Then the page shows the
   *  catalog cause and hints, the red ampel and a link to upload a new video. */
  const fake = new FakeJobs();
  fake.light = "rot";
  await serve(page, fake, (f) => {
    f.job.status = "running";
    f.jobEvent();
    f.stage(0, "running", 3000);
    f.ingestDone = true;
    f.stage(0, "quality_insufficient");
    f.end("failed", {
      exit_code: 20,
      error: "Die Aufnahme reicht für ein 3D-Modell nicht aus.",
      error_code: "ingest.quality_red",
      hints: HINTS_RED,
    });
  });
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await page.getByRole("button", { name: "Verarbeiten" }).click();

  const result = page.locator("#result-panel");
  await expect(result).toContainText("Nächster Schritt");
  await expect(result).toContainText("Die Aufnahme reicht für ein 3D-Modell nicht aus.");
  await expect(result.locator("li")).toHaveText(HINTS_RED);
  await expect(result.getByRole("link", { name: "Neues Video hochladen" })).toHaveAttribute("href", `./upload.html?scan=${SCAN.id}`);
  await expect(page.locator("#quality summary")).toHaveText("Aufnahmequalität unzureichend");
  await expect(page.locator('#step-list li[data-stage="ingest"] .badge')).toHaveText("Aufnahme reicht nicht");
  await expect(page.getByRole("link", { name: "Begehung öffnen" })).toHaveCount(0);
});

test("a red ampel can be processed anyway after a confirmation (KAN-99)", async ({ page }) => {
  /** Given an ingest stopped by the red ampel, When "Trotzdem verarbeiten" is tapped and confirmed,
   *  Then a new job with accept_quality starts, runs to the end, and the ampel notes that the
   *  recording was processed anyway. Cancelling the confirmation starts nothing. */
  const fake = new FakeJobs();
  fake.light = "rot";
  await serve(page, fake, (f) => {
    if (f.posted.length === 1) {
      f.job.status = "running";
      f.jobEvent();
      f.stage(0, "running", 3000);
      f.ingestDone = true;
      f.stage(0, "quality_insufficient");
      f.end("failed", { exit_code: 20, error: "Die Aufnahmequalität reicht nicht.", error_code: "ingest.quality_red", hints: HINTS_RED });
      return;
    }
    // the second job: a new id, ingest only warns
    f.events = [];
    Object.assign(f.job, { id: "job0002", status: "running", exit_code: null, error: null, error_code: null, hints: [], stages_done: 0, progress: 0 });
    f.accepted = true;
    f.ingestDone = false;
    f.jobEvent();
    f.run(0, 4);
    f.end("succeeded", { progress: 100, stages_done: 4 });
  });
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await page.getByRole("button", { name: "Verarbeiten" }).click();
  const accept = page.getByRole("button", { name: "Trotzdem verarbeiten" });
  await expect(accept).toBeVisible();
  await expect(page.locator("#result-panel").getByRole("link", { name: "Neues Video hochladen" })).toBeVisible();

  page.once("dialog", (dialog) => void dialog.dismiss());
  await accept.click();
  await expect(accept).toBeVisible();
  expect(fake.posted).toHaveLength(1);

  page.once("dialog", (dialog) => {
    expect(dialog.message()).toMatch(/^Die Aufnahmequalität ist rot\. Trotzdem verarbeiten\?/);
    void dialog.accept();
  });
  await accept.click();

  await expect(page.getByRole("link", { name: "Begehung öffnen" })).toBeVisible();
  expect(fake.posted).toEqual([{ scan_id: SCAN.id }, { scan_id: SCAN.id, accept_quality: true }]);
  await expect(accept).toBeHidden();
  await expect(page.locator("#quality summary")).toHaveText("Aufnahmequalität unzureichend");
  await expect(page.locator("#quality p.note")).toHaveText(/Trotz roter Ampel auf Wunsch verarbeitet/);
});

test("exit 30 after the automatic retry offers a retry that finishes the job (AC 2, 3)", async ({ page }) => {
  /** Given recon fails with OOM twice (automatic retry with the smaller profile included), When the job
   *  ends, Then the page explains it and shows the retry warning; "Erneut versuchen" resumes the job,
   *  which replays its old events and then succeeds with "Begehung öffnen". */
  const fake = new FakeJobs();
  const warning = "Stufe recon: zu wenig Speicher, Wiederholung mit Profil low_vram_6gb.";
  const log = await serve(
    page,
    fake,
    (f) => {
      f.job.status = "running";
      f.jobEvent();
      f.run(0, 2);
      f.stage(2, "running", 1800);
      f.stage(2, "oom");
      f.job.warnings = [warning];
      f.job.oom_retried = true;
      f.stage(2, "running", 1800);
      f.stage(2, "oom");
      f.end("failed", { exit_code: 30, error: "Der Grafikspeicher (VRAM) hat nicht gereicht.", error_code: "common.gpu_oom", hints: ["Abhilfe: andere GPU-Programme schließen."] });
    },
    (f) => {
      f.job.status = "running";
      f.jobEvent();
      f.run(2, 4);
      f.end("succeeded", { progress: 100, stages_done: 4 });
    },
  );
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await page.getByRole("button", { name: "Verarbeiten" }).click();

  const result = page.locator("#result-panel");
  await expect(result).toContainText("automatischen Wiederholung");
  await expect(page.locator("#job-warnings")).toContainText(warning);
  await result.getByRole("button", { name: "Erneut versuchen" }).click();

  await expect(page.getByRole("link", { name: "Begehung öffnen" })).toBeVisible();
  await expect(page.locator("#step-list .badge")).toHaveText(["fertig", "fertig", "fertig", "fertig"]);
  expect(log).toContain("POST /api/jobs/job0001/resume");
});

test("the scan overview leads to the processing page", async ({ page }) => {
  /** Given an uploaded scan, Then its card offers "Verarbeiten" linking to process.html. */
  const fake = new FakeJobs();
  await serve(page, fake, () => {});
  await page.goto("./scans.html");
  await expect(page.locator(`li[data-scan="${SCAN.id}"]`).getByRole("link", { name: "Verarbeiten" })).toHaveAttribute(
    "href",
    `./process.html?scan=${SCAN.id}`,
  );
});

function failedQualityJob(fake: FakeJobs): Job {
  return {
    ...fake.job,
    status: "failed",
    current_stage: "ingest",
    exit_code: 20,
    error: "Die Aufnahme reicht für ein 3D-Modell nicht aus.",
    error_code: "ingest.quality_red",
    hints: HINTS_RED,
    finished: "2026-12-04T10:00:00Z",
  };
}

test("exit 20 stays visible until a new video is uploaded (AC 2)", async ({ page }) => {
  /** Given the last job failed with exit 20, When the page opens again without a new flight, Then it
   *  shows that failure; after a new upload (flight added later) it shows no stale message or ampel. */
  const fake = new FakeJobs();
  fake.light = "rot";
  fake.ingestDone = true;
  fake.scan = { ...SCAN, status: "failed" };
  fake.history = [failedQualityJob(fake)];
  await serve(page, fake, () => {});
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await expect(page.locator("#result-panel")).toContainText("Die Aufnahme reicht für ein 3D-Modell nicht aus.");
  await expect(page.locator("#quality summary")).toHaveText("Aufnahmequalität unzureichend");

  fake.flights = [...fake.flights, { id: "f02", added: "2026-12-04T11:00:00Z", source_name: "flug2.mp4", duration_s: 60 }];
  fake.scan = { ...fake.scan, flights: 2 };
  await page.reload();

  await expect(page.getByRole("button", { name: "Verarbeiten" })).toBeVisible();
  await expect(page.locator("#result-panel")).toBeHidden();
  await expect(page.locator("#quality")).toBeHidden();
});

test("after exit 20 'Video ersetzen' removes the flight and leads to the upload page (KAN-83)", async ({ page }) => {
  /** Given the last job failed with exit 20, When "Video ersetzen" is confirmed, Then DELETE is sent for the
   *  chosen flight and the page goes to the upload page of the scan; cancelling sends nothing. */
  const fake = new FakeJobs();
  fake.light = "rot";
  fake.ingestDone = true;
  fake.scan = { ...SCAN, status: "failed", flights: 2 };
  fake.history = [failedQualityJob(fake)];
  fake.flights = [
    { id: "f01", added: "2026-12-04T09:20:00Z", source_name: "alt.mp4", duration_s: 90 },
    { id: "f02", added: "2026-12-04T09:40:00Z", source_name: "dunkel.mp4", duration_s: 65 },
  ];
  await serve(page, fake, () => {});
  const removed: string[] = [];
  await page.route(`**/api/scans/${SCAN.id}/flights/*`, (route) => {
    removed.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
    return route.fulfill({ status: 204 });
  });
  await page.route("**/upload.html**", (route) => route.fulfill({ status: 200, contentType: "text/html", body: "<title>upload</title>" }));
  await page.goto(`./process.html?scan=${SCAN.id}`);

  await page.getByRole("button", { name: "Video ersetzen" }).click();
  await expect(page.locator("#replace-select")).toHaveValue("f02"); // the newest is preselected
  await expect(page.locator("#replace-text")).toContainText("dunkel.mp4 · 1:05 min");
  await page.locator("#replace-select").selectOption("f01");
  await expect(page.locator("#replace-text")).toContainText("alt.mp4 · 1:30 min");
  await page.locator("#replace-cancel").click();
  expect(removed).toEqual([]);

  await page.getByRole("button", { name: "Video ersetzen" }).click();
  await page.locator("#replace-select").selectOption("f01");
  await page.locator("#replace-confirm").click();

  await expect(page).toHaveURL(new RegExp(`/upload\\.html\\?scan=${SCAN.id}$`));
  expect(removed).toEqual([`DELETE /api/scans/${SCAN.id}/flights/f01`]);
});

test("a refused event stream ends the waiting with a clear message", async ({ page }) => {
  /** Given the server refuses the event stream (e.g. job deleted on another device), Then the page does
   *  not wait forever with "neuer Versuch läuft" but asks to reload. */
  const fake = new FakeJobs();
  fake.eventsStatus = 404;
  await serve(page, fake, (f) => void (f.job.status = "running"));
  await page.goto(`./process.html?scan=${SCAN.id}`);
  await page.getByRole("button", { name: "Verarbeiten" }).click();

  await expect(page.locator("#process-error")).toContainText("Der Server liefert keinen Fortschritt mehr.");
  await expect(page.locator("#job-offline")).toBeHidden();
});
