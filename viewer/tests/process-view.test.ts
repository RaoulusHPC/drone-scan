// SPDX-License-Identifier: AGPL-3.0-or-later
// Processing page helpers (KAN-53, US-038): progress from SSE events, remaining time (KAN-93),
// next step after exit 20/30.
import { describe, expect, it } from "vitest";
import {
  type Job,
  type JobEvent,
  applyEvent,
  canAcceptQuality,
  clockOffset,
  initialProgress,
  jobRequest,
  nextStep,
  processHref,
  remainingAt,
  remainingLine,
  remainingText,
  stageLabel,
} from "../src/process-view";

const STAGES = ["ingest", "sfm", "recon", "compress"];

function job(overrides: Partial<Job> = {}): Job {
  return {
    id: "j1",
    scan_id: "wohnung-eg",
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
    ...overrides,
  };
}

function stageEvent(index: number, status: JobEvent["stage_status"], extra: Partial<JobEvent> = {}): JobEvent {
  return {
    seq: index + 1,
    job_id: "j1",
    type: "stage",
    status: "running",
    stage: STAGES[index] ?? null,
    stage_status: status,
    stage_index: index,
    stage_count: STAGES.length,
    percent: index * 25,
    warnings: [],
    hints: [],
    error: null,
    error_code: null,
    ...extra,
  };
}

describe("steps", () => {
  it("names every pipeline stage in German", () => {
    for (const stage of STAGES) expect(stageLabel(stage)).not.toBe(stage);
    expect(stageLabel("unbekannt")).toBe("unbekannt");
  });

  it("starts from the job: finished stages ok, the running one running", () => {
    const progress = initialProgress(job({ status: "running", stages_done: 2, current_stage: "recon", progress: 50 }));
    expect(progress.steps.map((s) => s.status)).toEqual(["ok", "ok", "running", "pending"]);
    expect(progress.percent).toBe(50);
  });

  it("follows stage events and keeps the input unchanged", () => {
    const start = initialProgress(job());
    const running = applyEvent(start, stageEvent(0, "running"));
    const done = applyEvent(running, stageEvent(0, "skipped", { percent: 25 }));
    expect(start.steps[0]?.status).toBe("pending");
    expect(running.steps[0]?.status).toBe("running");
    expect(done.steps[0]?.status).toBe("skipped");
    expect(done.percent).toBe(25);
  });

  it("takes the remaining time from stage start events and drops it at the end", () => {
    const at = "2026-12-05T10:00:00Z";
    const running = applyEvent(initialProgress(job()), stageEvent(1, "running", { at, remaining_s: 600 }));
    expect(running.remaining).toEqual({ seconds: 600, at: Date.parse(at) });
    const final: JobEvent = { ...stageEvent(3, null), type: "job", status: "succeeded", stage_index: null, percent: 100 };
    expect(applyEvent(running, final).remaining).toBeNull();
  });
});

describe("remaining time", () => {
  const at = "2026-12-06T10:00:00Z";
  const t0 = Date.parse(at);

  it("replaces the estimate by every newer one of the running stage (KAN-93)", () => {
    const first = applyEvent(initialProgress(job()), stageEvent(2, "running", { at, remaining_s: 600 }));
    const later = "2026-12-06T10:20:00Z";
    const update = applyEvent(first, stageEvent(2, "running", { at: later, remaining_s: 900, stage_percent: 40 }));
    expect(update.remaining).toEqual({ seconds: 900, at: Date.parse(later) });
    expect(remainingLine(update, Date.parse(later) + 60_000)).toBe("noch ca. 14 min");
  });

  it("never says 'gleich fertig' when the estimate ran out: unknown, step and its duration", () => {
    // Given an estimate of 10 min for a stage started at t0, When 25 min have passed
    const running = applyEvent(
      initialProgress(job()),
      stageEvent(2, "running", { at, remaining_s: 600, stage_started: at }),
    );
    // Then the page admits it does not know and says what runs since when
    expect(remainingLine(running, t0 + 25 * 60_000)).toBe(
      "Restzeit unbekannt · 3D-Modell trainieren läuft seit 25 min",
    );
  });

  it("shows 'unknown' when the server cannot estimate (null remaining time)", () => {
    const started = "2026-12-06T09:00:00Z";
    const unknown = applyEvent(
      initialProgress(job()),
      stageEvent(1, "running", { at, remaining_s: null, stage_started: started }),
    );
    expect(unknown.unknown).toBe(true);
    expect(remainingLine(unknown, t0)).toBe("Restzeit unbekannt · Kamerapositionen berechnen läuft seit 1 h 00 min");
  });

  it("estimates while no event has arrived yet", () => {
    expect(remainingLine(initialProgress(job({ status: "running" })), t0)).toBe("Restzeit wird geschätzt …");
  });

  it("counts down from the event time on the server clock", () => {
    const at = Date.parse("2026-12-05T10:00:00Z");
    expect(remainingAt({ seconds: 600, at }, at + 120_000)).toBe(480);
    expect(remainingAt({ seconds: 600, at }, at - 5_000)).toBe(600); // clock jitter: never more
    expect(remainingAt(null, at)).toBeNull();
  });

  it("is coarse and never negative", () => {
    expect(remainingText(null)).toBe("Restzeit wird geschätzt …");
    expect(remainingText(-30)).toBe("Restzeit unbekannt");
    expect(remainingText(30)).toBe("noch weniger als 1 min");
    expect(remainingText(61)).toBe("noch ca. 2 min");
    expect(remainingText(3 * 3600 + 5 * 60)).toBe("noch ca. 3 h 05 min");
  });

  it("corrects the phone clock by the server's Date header", () => {
    const client = Date.parse("2026-12-05T10:00:00Z");
    expect(clockOffset("Sat, 05 Dec 2026 10:02:00 GMT", client)).toBe(120_000);
    expect(clockOffset(null, client)).toBe(0);
    expect(clockOffset("kaputt", client)).toBe(0);
  });
});

describe("next step", () => {
  it("opens the walkthrough after success", () => {
    expect(nextStep(job({ status: "succeeded" }))).toMatchObject({ action: "walkthrough", label: "Begehung öffnen" });
  });

  it("asks for a new video after exit 20 (quality)", () => {
    const step = nextStep(job({ status: "failed", exit_code: 20, error_code: "ingest.quality_red" }));
    expect(step).toMatchObject({ action: "upload", label: "Neues Video hochladen" });
    expect(step.text).toMatch(/Nächster Schritt/);
  });

  it("offers a retry after exit 30 and says the automatic retry already ran", () => {
    const retried = nextStep(job({ status: "failed", exit_code: 30, oom_retried: true }));
    expect(retried).toMatchObject({ action: "retry", label: "Erneut versuchen" });
    expect(retried.text).toMatch(/automatischen Wiederholung/);
    expect(nextStep(job({ status: "failed", exit_code: 30 })).text).not.toMatch(/automatischen Wiederholung/);
  });

  it("asks for a video after exit 10 and offers a retry after other errors", () => {
    expect(nextStep(job({ status: "failed", exit_code: 10 })).action).toBe("upload");
    expect(nextStep(job({ status: "failed", exit_code: 1 })).action).toBe("retry");
  });

  it("offers 'Trotzdem verarbeiten' only after a red ampel stopped ingest (KAN-99)", () => {
    /** Given finished jobs, Then only the one stopped by ingest.quality_red may be processed anyway. */
    expect(canAcceptQuality(job({ status: "failed", exit_code: 20, error_code: "ingest.quality_red" }))).toBe(true);
    expect(canAcceptQuality(job({ status: "failed", exit_code: 20, error_code: "sfm.no_model" }))).toBe(false);
    expect(canAcceptQuality(job({ status: "failed", exit_code: 20, error_code: "ingest.too_few_frames" }))).toBe(false);
    expect(canAcceptQuality(job({ status: "succeeded" }))).toBe(false);
  });

  it("resumes cancelled and interrupted jobs; nothing while the job runs", () => {
    expect(nextStep(job({ status: "cancelled" }))).toMatchObject({ action: "resume", label: "Fortsetzen" });
    expect(nextStep(job({ status: "interrupted" })).action).toBe("resume");
    expect(nextStep(job({ status: "running" })).action).toBe("none");
  });
});

it("links the processing page of a scan", () => {
  expect(processHref("haus a")).toBe("./process.html?scan=haus%20a");
});

describe("quick preview (KAN-100)", () => {
  it("asks the server for a preview only when it was chosen", () => {
    /** Given the choice on the start panel, When the job request is built,
     *  Then "Vorschau (schnell)" sends preview: true and "Volle Qualität" leaves it out
     *  (the server's own profile). */
    expect(JSON.parse(jobRequest("haus-eg", { preview: true }))).toEqual({ scan_id: "haus-eg", preview: true });
    expect(JSON.parse(jobRequest("haus-eg", { preview: false }))).toEqual({ scan_id: "haus-eg" });
    expect(JSON.parse(jobRequest("haus-eg"))).toEqual({ scan_id: "haus-eg" });
  });

  it("keeps the preview choice when a red ampel is accepted (KAN-99)", () => {
    /** Given a stopped preview job, When "Trotzdem verarbeiten" starts a new one,
     *  Then the request carries both flags. */
    expect(JSON.parse(jobRequest("haus-eg", { preview: true, acceptQuality: true }))).toEqual({
      scan_id: "haus-eg",
      preview: true,
      accept_quality: true,
    });
    expect(JSON.parse(jobRequest("haus-eg", { acceptQuality: true }))).toEqual({ scan_id: "haus-eg", accept_quality: true });
  });

  it("says after a preview that the full quality can follow", () => {
    const step = nextStep(job({ status: "succeeded", preview: true }));
    expect(step).toMatchObject({ action: "walkthrough", label: "Vorschau öffnen" });
    expect(step.text).toMatch(/Vorschau/);
    expect(step.text).toMatch(/Volle Qualität berechnen/);
    expect(nextStep(job({ status: "succeeded", preview: false })).text).not.toMatch(/Vorschau/);
  });
});
