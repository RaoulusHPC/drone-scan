// SPDX-License-Identifier: AGPL-3.0-or-later
// Processing page of the PWA (KAN-53, US-038): one tap on "Verarbeiten" starts the pipeline job on
// the server (POST /api/jobs), the page follows it over SSE with steps, percent and remaining
// time, shows the quality ampel after ingest, the next step after an error (exit 20/30) and at
// the end "Begehung öffnen". The pure helpers are in src/process-view.ts.

import "./style.css";
import "./upload.css";
import "./scans.css";
import "./process.css";
import { aboutView } from "./about";
import {
  ACCEPT_QUALITY_CONFIRM,
  ACCEPT_QUALITY_LABEL,
  FINAL,
  type Job,
  type JobEvent,
  type NextStep,
  type Progress,
  applyEvent,
  canAcceptQuality,
  clockOffset,
  initialProgress,
  jobRequest,
  nextStep,
  remainingLine,
  stepText,
  stepTone,
} from "./process-view";
import { type ModelState, type PublishedModel, PREVIEW_BADGE, isOlderModel, modelHref, olderModelText } from "./model-view";
import { registerServiceWorker } from "./pwa";
import { renderQuality } from "./quality-panel";
import {
  type FlightSummary,
  type ScanSummary,
  flightLabel,
  flightUrl,
  newestFlight,
  removeFlightText,
  uploadHref,
  walkthroughHref,
} from "./scans-view";
import { UploadError, apiError } from "./upload-client";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

const SERVER_UNREACHABLE =
  "Der drone-scan-Server ist nicht erreichbar. Abhilfe: auf dem Laptop `drone-scan serve` starten " +
  "und die Seite neu laden.";
const NO_SCAN = "Kein Scan gewählt. Abhilfe: in „Alle Scans“ einen Scan auswählen.";
const CONNECTION_LOST = "Verbindung zum Server unterbrochen, neuer Versuch läuft … Die Verarbeitung läuft auf dem Laptop weiter.";
const STREAM_REFUSED =
  "Der Server liefert keinen Fortschritt mehr. Abhilfe: Seite neu laden; die Verarbeitung läuft auf dem Laptop weiter.";
/** The remaining time is coarse (minutes): a slow tick is enough. */
const TICK_MS = 5_000;

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`#${id} missing in process.html`);
  return node as T;
}

const ui = {
  scanName: el<HTMLParagraphElement>("scan-name"),
  loading: el<HTMLParagraphElement>("process-loading"),
  error: el<HTMLDivElement>("process-error"),
  errorText: el<HTMLParagraphElement>("process-error-text"),
  errorHints: el<HTMLUListElement>("process-error-hints"),
  startPanel: el<HTMLElement>("start-panel"),
  startText: el<HTMLParagraphElement>("start-text"),
  start: el<HTMLButtonElement>("start-button"),
  qualityChoice: el<HTMLFieldSetElement>("quality-choice"),
  startWalkthrough: el<HTMLAnchorElement>("start-walkthrough"),
  progressPanel: el<HTMLElement>("progress-panel"),
  progress: el<HTMLProgressElement>("job-progress"),
  status: el<HTMLParagraphElement>("job-status"),
  remaining: el<HTMLParagraphElement>("job-remaining"),
  offline: el<HTMLParagraphElement>("job-offline"),
  steps: el<HTMLOListElement>("step-list"),
  warnings: el<HTMLUListElement>("job-warnings"),
  cancel: el<HTMLButtonElement>("cancel-button"),
  quality: el<HTMLDetailsElement>("quality"),
  resultPanel: el<HTMLElement>("result-panel"),
  resultText: el<HTMLParagraphElement>("result-text"),
  resultCause: el<HTMLParagraphElement>("result-cause"),
  resultHints: el<HTMLUListElement>("result-hints"),
  resultLink: el<HTMLAnchorElement>("result-link"),
  resultButton: el<HTMLButtonElement>("result-button"),
  fullButton: el<HTMLButtonElement>("full-button"),
  replaceButton: el<HTMLButtonElement>("replace-button"),
  acceptButton: el<HTMLButtonElement>("accept-button"),
  replaceDialog: el<HTMLDialogElement>("replace-dialog"),
  replaceText: el<HTMLParagraphElement>("replace-text"),
  replaceChoice: el<HTMLParagraphElement>("replace-choice"),
  replaceSelect: el<HTMLSelectElement>("replace-select"),
  uploadLink: el<HTMLAnchorElement>("upload-link"),
  lastModel: el<HTMLElement>("last-model"),
  lastModelText: el<HTMLParagraphElement>("last-model-text"),
  lastModelLink: el<HTMLAnchorElement>("last-model-link"),
};

// source code notice (KAN-74, AGPL-3.0 section 13), as on the other pages
const about = aboutView(__BUILD_INFO__);
el<HTMLParagraphElement>("about-license").textContent = about.licenseText;
el<HTMLParagraphElement>("about-version").textContent = about.versionText;
Object.assign(el<HTMLAnchorElement>("source-link"), { textContent: about.linkText, href: about.href });

const scanId = new URLSearchParams(window.location.search).get("scan") ?? "";
let progress: Progress | null = null;
let source: EventSource | null = null;
let job: Job | null = null;
let offsetMs = 0; // server clock minus phone clock
let qualityLoaded = false;
let wakeLock: WakeLockSentinel | null = null;
let model: PublishedModel | null = null; // last successfully computed model (KAN-91)

/** The older model stays open while a job waits or runs, failed or videos are newer. */
function showLastModel(state: ModelState): void {
  const older = isOlderModel(model, state) ? model : null;
  ui.lastModel.hidden = !older;
  if (!older) return;
  ui.lastModelText.textContent = olderModelText(older.finished, state);
  ui.lastModelLink.href = modelHref(scanId, older, state);
}

/** Model after a job ended; null if the server has none (or is gone). */
async function fetchModel(): Promise<PublishedModel | null> {
  try {
    const response = await fetch(`/api/scans/${encodeURIComponent(scanId)}/model`);
    return response.ok ? ((await response.json()) as PublishedModel) : null;
  } catch {
    return null;
  }
}

function list(items: readonly string[]): HTMLLIElement[] {
  return items.map((text) => Object.assign(document.createElement("li"), { textContent: text }));
}

function showError(err: unknown): void {
  const known = err instanceof UploadError;
  ui.errorText.textContent = known ? err.message : SERVER_UNREACHABLE;
  ui.errorHints.replaceChildren(...list(known ? err.hints : []));
  ui.error.hidden = false;
}

function clearError(): void {
  ui.error.hidden = true;
}

async function request(url: string, init?: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch {
    throw new UploadError(SERVER_UNREACHABLE, null, [], true);
  }
  if (!response.ok) throw await apiError(response);
  return response;
}

async function getJob(url: string, init?: RequestInit): Promise<Job> {
  const response = await request(url, init);
  offsetMs = clockOffset(response.headers.get("Date"), Date.now());
  return (await response.json()) as Job;
}

async function keepScreenOn(on: boolean): Promise<void> {
  try {
    if (on && !wakeLock && "wakeLock" in navigator) {
      wakeLock = await navigator.wakeLock.request("screen");
      wakeLock.addEventListener("release", () => void (wakeLock = null));
    }
    if (!on && wakeLock) {
      await wakeLock.release();
      wakeLock = null;
    }
  } catch {
    wakeLock = null; // optional: the job runs on the laptop anyway
  }
}

// --- quality ampel (KAN-34) -----------------------------------------------------------
async function loadQuality(): Promise<void> {
  qualityLoaded = true;
  try {
    const response = await fetch(`/api/scans/${encodeURIComponent(scanId)}/results/ingest`);
    if (response.ok) renderQuality(ui.quality, await response.json());
  } catch {
    // no report yet: no ampel (not an error)
  }
}

/** The ampel belongs to the current ingest result: load it once ingest has ended. */
function maybeLoadQuality(): void {
  const ingest = progress?.steps.find((step) => step.stage === "ingest");
  if (!qualityLoaded && ingest && ingest.status !== "pending" && ingest.status !== "running") void loadQuality();
}

// --- progress -------------------------------------------------------------------------
function renderRemaining(): void {
  if (!progress || FINAL.has(progress.status)) {
    ui.remaining.textContent = "";
    return;
  }
  if (progress.status === "queued") {
    ui.remaining.textContent = "Wartet, bis die Grafikkarte frei ist …";
    return;
  }
  ui.remaining.textContent = remainingLine(progress, Date.now() + offsetMs);
}

function renderProgress(): void {
  if (!progress) return;
  ui.progressPanel.hidden = false;
  ui.progress.value = progress.percent;
  const running = progress.steps.findIndex((step) => step.status === "running" || step.status === "oom");
  const current = progress.steps[running];
  const status = current
    ? `Schritt ${running + 1} von ${progress.steps.length}: ${current.label} · ${Math.floor(progress.percent)} %`
    : `${Math.floor(progress.percent)} %`;
  ui.status.textContent = job?.preview ? `${PREVIEW_BADGE} · ${status}` : status;
  ui.steps.replaceChildren(
    ...progress.steps.map((step) => {
      const item = document.createElement("li");
      item.dataset["stage"] = step.stage;
      item.dataset["status"] = step.status;
      const badge = Object.assign(document.createElement("span"), { className: "badge", textContent: stepText(step.status) });
      badge.dataset["tone"] = stepTone(step.status);
      item.append(Object.assign(document.createElement("span"), { textContent: step.label }), badge);
      return item;
    }),
  );
  ui.warnings.replaceChildren(...list(progress.warnings));
  ui.warnings.hidden = progress.warnings.length === 0;
  ui.cancel.hidden = FINAL.has(progress.status);
  renderRemaining();
  maybeLoadQuality();
}

function onEvent(message: MessageEvent<string>): void {
  if (!progress) return;
  ui.offline.hidden = true;
  const event = JSON.parse(message.data) as JobEvent;
  if (event.type === "stage" && event.stage === "ingest" && event.stage_status === "running") qualityLoaded = false;
  progress = applyEvent(progress, event);
  renderProgress();
  if (event.status === "queued" || event.status === "running") showLastModel(event.status);
  if (event.type === "job" && FINAL.has(event.status)) {
    // A resumed job replays its earlier final event first: only a final job ends the page.
    const streamed = source;
    void getJob(`/api/jobs/${encodeURIComponent(event.job_id)}`).then((current) => {
      if (!FINAL.has(current.status) || source !== streamed) return;
      closeStream();
      finish(current);
    }, showError);
  }
}

function closeStream(): void {
  source?.close();
  source = null;
  ui.offline.hidden = true;
}

function follow(current: Job): void {
  job = current;
  progress = initialProgress(current);
  qualityLoaded = false;
  ui.startPanel.hidden = true;
  ui.resultPanel.hidden = true;
  showLastModel(current.status === "queued" ? "queued" : "running");
  if (progress.steps[0]?.status === "pending" || progress.steps[0]?.status === "running") ui.quality.hidden = true;
  document.body.dataset["state"] = "running";
  renderProgress();
  void keepScreenOn(true);
  closeStream();
  source = new EventSource(`/api/jobs/${encodeURIComponent(current.id)}/events`);
  source.addEventListener("job", onEvent);
  source.addEventListener("stage", onEvent);
  source.addEventListener("open", () => void (ui.offline.hidden = true));
  const stream = source;
  source.addEventListener("error", () => {
    if (source !== stream) return;
    if (stream.readyState !== EventSource.CLOSED) {
      // EventSource reconnects by itself and continues after Last-Event-ID
      Object.assign(ui.offline, { hidden: false, textContent: CONNECTION_LOST });
      return;
    }
    // reconnect refused (e.g. scan deleted on another device): EventSource gives up for good
    closeStream();
    void getJob(`/api/jobs/${encodeURIComponent(current.id)}`).then(
      (latest) => (FINAL.has(latest.status) ? finish(latest) : showError(new UploadError(STREAM_REFUSED, null, [], true))),
      showError,
    );
  });
}

// --- end of a job ---------------------------------------------------------------------
function showNext(step: NextStep, finished: Job): void {
  ui.resultPanel.hidden = false;
  ui.resultPanel.dataset["action"] = step.action;
  ui.resultText.textContent = step.text;
  ui.resultCause.textContent = finished.status === "failed" ? (finished.error ?? "") : "";
  ui.resultCause.hidden = !ui.resultCause.textContent;
  ui.resultHints.replaceChildren(...list(finished.hints));
  ui.resultLink.hidden = ui.resultButton.hidden = true;
  // after a preview the full quality follows; ingest and sfm come from the cache (KAN-100)
  Object.assign(ui.fullButton, { hidden: !(finished.status === "succeeded" && finished.preview), disabled: false });
  showLastModel(finished.status === "succeeded" ? "ready" : finished.status);
  // exit 20 (recording insufficient): the bad video can be removed instead of only adding another
  ui.replaceButton.hidden = !(finished.status === "failed" && finished.exit_code === 20);
  // red ampel (KAN-99): the pilot may process the recording anyway, after a confirmation
  Object.assign(ui.acceptButton, { hidden: !canAcceptQuality(finished), disabled: false, textContent: ACCEPT_QUALITY_LABEL });
  if (step.action === "walkthrough" || step.action === "upload") {
    Object.assign(ui.resultLink, { hidden: step.action === "walkthrough", textContent: step.label, href: uploadHref(finished.scan_id) });
    if (step.action === "walkthrough") {
      // the new model is published before the job reports success: open that copy (the stage
      // results only on a server without published models)
      void fetchModel().then((fresh) => {
        model = fresh ?? model;
        const href = fresh ? modelHref(finished.scan_id, fresh) : walkthroughHref(finished.scan_id);
        Object.assign(ui.resultLink, { hidden: false, href });
      });
    }
  } else if (step.action === "retry" || step.action === "resume") {
    Object.assign(ui.resultButton, { hidden: false, disabled: false, textContent: step.label });
  }
}

function finish(finished: Job): void {
  job = finished;
  if (progress) {
    // the job is the truth: stages it finished are done even if their events were not seen
    const steps = progress.steps.map((step, index) =>
      index < finished.stages_done && step.status !== "skipped" ? { ...step, status: "ok" as const } : step,
    );
    progress = { ...progress, steps, status: finished.status, percent: finished.progress, warnings: [...finished.warnings] };
    renderProgress();
  }
  document.body.dataset["state"] = finished.status;
  void keepScreenOn(false);
  showNext(nextStep(finished), finished);
}

// --- actions --------------------------------------------------------------------------
/** The choice on the start panel (KAN-100): "Vorschau (schnell)" or "Volle Qualität". */
function previewChosen(): boolean {
  return ui.qualityChoice.querySelector<HTMLInputElement>('input[name="quality"]:checked')?.value === "preview";
}

async function start(preview: boolean, acceptQuality = false): Promise<void> {
  clearError();
  ui.start.disabled = ui.fullButton.disabled = ui.acceptButton.disabled = true;
  try {
    follow(await getJob("/api/jobs", { method: "POST", headers: { "Content-Type": "application/json" }, body: jobRequest(scanId, { preview, acceptQuality }) }));
  } catch (err) {
    if (err instanceof UploadError && err.code === "server.job_conflict") {
      try {
        const active = await activeJob(); // started meanwhile, e.g. on another device: follow it
        if (active) return follow(active);
      } catch (inner) {
        return showError(inner);
      }
    }
    showError(err);
  } finally {
    ui.start.disabled = ui.fullButton.disabled = ui.acceptButton.disabled = false;
  }
}

/** "Trotzdem verarbeiten" (KAN-99): a new job whose ingest only warns about the red ampel. */
function acceptQuality(): void {
  // the new job keeps the choice of the stopped one (preview or full quality, KAN-100)
  if (window.confirm(ACCEPT_QUALITY_CONFIRM)) void start(Boolean(job?.preview), true);
}

async function resume(): Promise<void> {
  if (!job) return;
  clearError();
  ui.resultButton.disabled = true;
  try {
    follow(await getJob(`/api/jobs/${encodeURIComponent(job.id)}/resume`, { method: "POST" }));
  } catch (err) {
    ui.resultButton.disabled = false;
    showError(err);
  }
}

/** "Video ersetzen" (KAN-83): remove a flight after a confirmation, then go to the upload page. */
async function replaceVideo(): Promise<void> {
  clearError();
  let flights: FlightSummary[];
  try {
    flights = (await (await request(`/api/scans/${encodeURIComponent(scanId)}/flights`)).json()) as FlightSummary[];
  } catch (err) {
    return showError(err);
  }
  const newest = newestFlight(flights);
  if (!newest) {
    window.location.assign(uploadHref(scanId)); // nothing to remove
    return;
  }
  ui.replaceSelect.replaceChildren(
    ...flights.map((flight) => Object.assign(document.createElement("option"), { value: flight.id, textContent: flightLabel(flight), selected: flight.id === newest.id })),
  );
  ui.replaceChoice.hidden = flights.length === 1;
  const describe = (): void => {
    const chosen = flights.find((flight) => flight.id === ui.replaceSelect.value) ?? newest;
    ui.replaceText.textContent = removeFlightText(chosen, flights.length - 1);
  };
  ui.replaceSelect.onchange = describe;
  describe();
  ui.replaceDialog.returnValue = "";
  ui.replaceDialog.onclose = () => {
    if (ui.replaceDialog.returnValue === "replace") void removeAndUpload(ui.replaceSelect.value);
  };
  ui.replaceDialog.showModal();
}

async function removeAndUpload(flightId: string): Promise<void> {
  ui.replaceButton.disabled = true;
  try {
    await request(flightUrl(scanId, flightId), { method: "DELETE" });
  } catch (err) {
    ui.replaceButton.disabled = false;
    showError(err);
    return;
  }
  window.location.assign(uploadHref(scanId));
}

async function cancel(): Promise<void> {
  if (!job || !window.confirm("Verarbeitung abbrechen? Fertige Schritte bleiben erhalten, später geht es dort weiter.")) return;
  clearError();
  ui.cancel.disabled = true;
  try {
    await request(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
  } catch (err) {
    showError(err);
  } finally {
    ui.cancel.disabled = false;
  }
}

async function activeJob(): Promise<Job | null> {
  const jobs = (await (await request(`/api/jobs?scan_id=${encodeURIComponent(scanId)}`)).json()) as Job[];
  return jobs.find((j) => j.status === "queued" || j.status === "running") ?? null;
}

// --- page start -----------------------------------------------------------------------
function showStart(scan: ScanSummary): void {
  ui.startPanel.hidden = false;
  document.body.dataset["state"] = "idle";
  if (scan.flights === 0) {
    ui.startText.textContent = "Der Scan enthält noch kein Video. Nächster Schritt: ein Flugvideo hochladen.";
    ui.start.hidden = ui.qualityChoice.hidden = true;
    return;
  }
  const preview = scan.status === "ready" && Boolean(scan.model?.preview);
  ui.startText.textContent = preview
    ? "Die Vorschau ist fertig. Für die volle Qualität „Volle Qualität“ wählen und verarbeiten; die Vorschau bleibt bis dahin begehbar."
    : scan.status === "ready"
      ? "Die Begehung ist fertig. Verarbeiten ist nur nötig, wenn neue Videos dazugekommen sind."
      : "Aus den Videos entsteht ein 3D-Modell für die Begehung. Die Verarbeitung läuft auf dem Laptop; diese Seite kann offen bleiben oder später wieder geöffnet werden.";
  ui.startWalkthrough.textContent = preview ? "Vorschau öffnen" : "Begehung öffnen";
  ui.startWalkthrough.hidden = scan.status !== "ready";
  ui.startWalkthrough.href = scan.model ? modelHref(scan.id, scan.model) : walkthroughHref(scan.id);
  showLastModel(scan.status);
}

async function load(): Promise<void> {
  if (!scanId) {
    showError(new UploadError(NO_SCAN, null, [], false));
    ui.loading.hidden = true;
    document.body.dataset["state"] = "error";
    return;
  }
  ui.uploadLink.href = uploadHref(scanId);
  try {
    const scans = (await (await request("/api/scans")).json()) as ScanSummary[];
    const scan = scans.find((s) => s.id === scanId);
    if (!scan) throw new UploadError("Diesen Scan gibt es nicht (mehr). Abhilfe: in „Alle Scans“ einen Scan auswählen.", null, [], false);
    ui.scanName.textContent = scan.name;
    model = scan.model ?? null;
    showLastModel(scan.status);
    const jobs = (await (await request(`/api/jobs?scan_id=${encodeURIComponent(scanId)}`)).json()) as Job[];
    const latest = jobs[0];
    if (latest && !FINAL.has(latest.status)) {
      follow(await getJob(`/api/jobs/${encodeURIComponent(latest.id)}`));
    } else {
      showStart(scan);
      // a flight added after the last job makes its result stale (e.g. new video after exit 20)
      const flights = (await (await request(`/api/scans/${encodeURIComponent(scanId)}/flights`)).json()) as { added: string }[];
      const ended = latest?.finished ? Date.parse(latest.finished) : Number.NaN;
      const stale = flights.some((f) => Date.parse(f.added) > ended);
      if (stale && scan.status !== "empty") {
        // old ampel and message belong to the old videos: they follow the next ingest
      } else if (latest && latest.status !== "succeeded") {
        job = latest;
        showNext(nextStep(latest), latest);
      }
      if (!stale && scan.status !== "empty" && scan.status !== "uploaded") void loadQuality();
    }
  } catch (err) {
    showError(err);
    document.body.dataset["state"] = "error";
  } finally {
    ui.loading.hidden = true;
  }
}

ui.start.addEventListener("click", () => void start(previewChosen()));
ui.fullButton.addEventListener("click", () => void start(false));
ui.resultButton.addEventListener("click", () => void resume());
ui.replaceButton.addEventListener("click", () => void replaceVideo());
ui.acceptButton.addEventListener("click", acceptQuality);
ui.cancel.addEventListener("click", () => void cancel());
document.addEventListener("visibilitychange", () => {
  // the browser drops the wake lock when the page is hidden
  if (document.visibilityState === "visible" && progress && !FINAL.has(progress.status)) void keepScreenOn(true);
});
window.setInterval(renderRemaining, TICK_MS);

void load();
