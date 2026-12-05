// SPDX-License-Identifier: AGPL-3.0-or-later
// Pure helpers of the processing page (KAN-53, US-038): step names, progress from the job's SSE
// events, remaining time and the next step after an error. The DOM part lives in src/process.ts;
// the server orchestrates the stages (POST /api/jobs, GET /api/jobs/{id}/events).

export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted";
export type StageStatus = "running" | "ok" | "skipped" | "input_missing" | "quality_insufficient" | "oom" | "error";
export type StepStatus = StageStatus | "pending";

/** GET /api/jobs/{id} (the fields the page uses). */
export interface Job {
  id: string;
  scan_id: string;
  stages: string[];
  status: JobStatus;
  stages_done: number;
  current_stage: string | null;
  progress: number;
  oom_retried: boolean;
  exit_code: number | null;
  error: string | null;
  error_code: string | null;
  warnings: string[];
  hints: string[];
  finished: string | null;
}

/** One event of GET /api/jobs/{id}/events (``data`` of an SSE message). */
export interface JobEvent {
  seq: number;
  job_id: string;
  type: "job" | "stage";
  status: JobStatus;
  stage: string | null;
  stage_status: StageStatus | null;
  stage_index: number | null;
  stage_count: number;
  percent: number;
  warnings: string[];
  hints: string[];
  error: string | null;
  error_code: string | null;
  at?: string;
  remaining_s?: number | null;
}

export const FINAL: ReadonlySet<JobStatus> = new Set(["succeeded", "failed", "cancelled", "interrupted"]);

const STAGE_LABEL: Readonly<Record<string, string>> = {
  ingest: "Einzelbilder auswählen",
  sfm: "Kamerapositionen berechnen",
  recon: "3D-Modell trainieren",
  compress: "Für die Begehung aufbereiten",
  search: "Suchindex anlegen",
};

const STEP_TEXT: Readonly<Record<StepStatus, string>> = {
  pending: "wartet",
  running: "läuft …",
  ok: "fertig",
  skipped: "fertig (schon vorhanden)",
  input_missing: "Eingabe fehlt",
  quality_insufficient: "Aufnahme reicht nicht",
  oom: "zu wenig Speicher, neuer Versuch",
  error: "Fehler",
};

export function stageLabel(stage: string): string {
  return STAGE_LABEL[stage] ?? stage;
}

export function stepText(status: StepStatus): string {
  return STEP_TEXT[status];
}

/** Colour class of a step, as the badges of the scan overview. */
export function stepTone(status: StepStatus): "ok" | "busy" | "error" | "idle" {
  if (status === "ok" || status === "skipped") return "ok";
  if (status === "running" || status === "oom") return "busy";
  if (status === "pending") return "idle";
  return "error";
}

export interface Step {
  stage: string;
  label: string;
  status: StepStatus;
}

/** State of the page, built from the job and then updated event by event. */
export interface Progress {
  status: JobStatus;
  percent: number;
  steps: Step[];
  warnings: string[];
  /** Remaining seconds as of ``at`` (ms since epoch, server clock); null: no estimate. */
  remaining: { seconds: number; at: number } | null;
}

export function initialProgress(job: Job): Progress {
  return {
    status: job.status,
    percent: job.progress,
    steps: job.stages.map((stage, index) => ({
      stage,
      label: stageLabel(stage),
      status: index < job.stages_done ? "ok" : stage === job.current_stage && job.status === "running" ? "running" : "pending",
    })),
    warnings: [...job.warnings],
    remaining: null,
  };
}

/** ``progress`` after ``event``; the input is not changed. */
export function applyEvent(progress: Progress, event: JobEvent): Progress {
  const next: Progress = { ...progress, status: event.status, percent: event.percent, steps: progress.steps.map((s) => ({ ...s })) };
  if (event.type === "job") {
    next.warnings = [...event.warnings];
    if (FINAL.has(event.status)) next.remaining = null;
    return next;
  }
  const step = event.stage_index === null ? undefined : next.steps[event.stage_index];
  if (step && event.stage_status) step.status = event.stage_status;
  if (event.stage_status === "running" && typeof event.remaining_s === "number" && event.at) {
    const at = Date.parse(event.at);
    next.remaining = Number.isNaN(at) ? null : { seconds: event.remaining_s, at };
  }
  return next;
}

/** Remaining seconds at ``serverNowMs``; may be negative when the estimate ran out. */
export function remainingAt(remaining: Progress["remaining"], serverNowMs: number): number | null {
  if (!remaining) return null;
  return remaining.seconds - Math.max(0, serverNowMs - remaining.at) / 1000;
}

/** Coarse German remaining time: the estimate is rough, seconds would pretend precision. */
export function remainingText(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds)) return "Restzeit wird geschätzt …";
  if (seconds <= 0) return "gleich fertig (dauert länger als geschätzt)";
  if (seconds < 60) return "noch weniger als 1 min";
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `noch ca. ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  return `noch ca. ${hours} h ${String(minutes % 60).padStart(2, "0")} min`;
}

/** Server clock minus client clock in ms, from the HTTP ``Date`` header (1 s resolution). */
export function clockOffset(dateHeader: string | null, clientNowMs: number): number {
  const server = dateHeader ? Date.parse(dateHeader) : Number.NaN;
  return Number.isNaN(server) ? 0 : server - clientNowMs;
}

export type NextAction = "upload" | "retry" | "resume" | "walkthrough" | "none";

export interface NextStep {
  action: NextAction;
  /** What happened and what to do now, in plain German. */
  text: string;
  /** Button label; empty for ``none``. */
  label: string;
}

/** What the pilot should do after the job ended (exit 20/30 per stage contract). */
export function nextStep(job: Job): NextStep {
  switch (job.status) {
    case "succeeded":
      return { action: "walkthrough", text: "Fertig. Das 3D-Modell ist bereit für die Begehung.", label: "Begehung öffnen" };
    case "cancelled":
      return {
        action: "resume",
        text: "Die Verarbeitung wurde abgebrochen. Fertige Schritte bleiben erhalten, Fortsetzen macht beim nächsten Schritt weiter.",
        label: "Fortsetzen",
      };
    case "interrupted":
      return {
        action: "resume",
        text: "Die Verarbeitung wurde unterbrochen (Server beendet oder abgestürzt). Fortsetzen macht beim unterbrochenen Schritt weiter.",
        label: "Fortsetzen",
      };
    case "failed":
      break;
    default:
      return { action: "none", text: "", label: "" };
  }
  if (job.exit_code === 20) {
    return {
      action: "upload",
      text: "Die Aufnahme reicht für ein 3D-Modell nicht aus. Nächster Schritt: den Raum nach den Hinweisen unten neu filmen und das Video hochladen.",
      label: "Neues Video hochladen",
    };
  }
  if (job.exit_code === 10) {
    return {
      action: "upload",
      text: "Es fehlen Eingabedaten, meist das Video. Nächster Schritt: ein Video hochladen und erneut verarbeiten.",
      label: "Video hochladen",
    };
  }
  if (job.exit_code === 30) {
    const retried = job.oom_retried ? ", auch nicht bei der automatischen Wiederholung mit kleinerem Profil" : "";
    return {
      action: "retry",
      text: `Der Speicher des Rechners hat nicht gereicht${retried}. Nächster Schritt: andere Programme auf dem Laptop schließen und erneut versuchen.`,
      label: "Erneut versuchen",
    };
  }
  return {
    action: "retry",
    text: "Bei der Verarbeitung ist ein Fehler aufgetreten. Nächster Schritt: erneut versuchen; hilft das nicht, die Hinweise unten beachten.",
    label: "Erneut versuchen",
  };
}

export function processHref(scanId: string): string {
  return `./process.html?scan=${encodeURIComponent(scanId)}`;
}
