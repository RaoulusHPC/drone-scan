// SPDX-License-Identifier: AGPL-3.0-or-later
// Processing page helpers (KAN-53, US-038): progress from SSE events, remaining time, next step
// after exit 20/30.
import { describe, expect, it } from "vitest";
import {
  type Job,
  type JobEvent,
  applyEvent,
  clockOffset,
  initialProgress,
  nextStep,
  processHref,
  remainingAt,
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
  it("counts down from the event time on the server clock", () => {
    const at = Date.parse("2026-12-05T10:00:00Z");
    expect(remainingAt({ seconds: 600, at }, at + 120_000)).toBe(480);
    expect(remainingAt({ seconds: 600, at }, at - 5_000)).toBe(600); // clock jitter: never more
    expect(remainingAt(null, at)).toBeNull();
  });

  it("is coarse and never negative", () => {
    expect(remainingText(null)).toBe("Restzeit wird geschätzt …");
    expect(remainingText(-30)).toMatch(/^gleich fertig/);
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

  it("resumes cancelled and interrupted jobs; nothing while the job runs", () => {
    expect(nextStep(job({ status: "cancelled" }))).toMatchObject({ action: "resume", label: "Fortsetzen" });
    expect(nextStep(job({ status: "interrupted" })).action).toBe("resume");
    expect(nextStep(job({ status: "running" })).action).toBe("none");
  });
});

it("links the processing page of a scan", () => {
  expect(processHref("haus a")).toBe("./process.html?scan=haus%20a");
});
