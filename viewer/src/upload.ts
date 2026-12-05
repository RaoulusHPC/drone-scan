// SPDX-License-Identifier: AGPL-3.0-or-later
// Upload page of the PWA (KAN-30): choose or create a scan, pick a flight video and upload it in
// resumable chunks (src/upload-client.ts). Shows progress, throughput and remaining time; after the
// upload the scan's flights are listed with their metadata.

import "./style.css";
import "./upload.css";
import { aboutView } from "./about";
import { processHref } from "./process-view";
import { registerServiceWorker } from "./pwa";
import {
  type Flight,
  RateMeter,
  STALL_MS,
  UploadError,
  UploadPaused,
  apiError,
  flightSummary,
  formatBytes,
  formatDuration,
  isPending,
  storageKey,
  uploadFlight,
  waitForFlight,
  xhrSender,
} from "./upload-client";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

const NEW_SCAN = "__new__";
/** Throughput is averaged over this window (phone uplinks fluctuate). */
const RATE_WINDOW_MS = 15_000;

const SERVER_UNREACHABLE =
  "Der drone-scan-Server ist nicht erreichbar. Abhilfe: auf dem Laptop `drone-scan serve` starten " +
  "und die Seite neu laden.";
const PREPARING = "Upload wird vorbereitet …";
const PREPARING_STALLED =
  `Der Server antwortet seit ${STALL_MS / 1000} s nicht. Die Seite versucht es weiter. Abhilfe: WLAN ` +
  "prüfen; hilft das nicht, „Pausieren“ und dann „Fortsetzen“ tippen. Bereits übertragene Teile " +
  "bleiben erhalten.";
const PENDING =
  "Upload fertig. Gerade läuft eine Verarbeitung dieses Scans: Das Video wird nach der laufenden " +
  "Verarbeitung übernommen. Die Seite kann offen bleiben oder geschlossen werden.";
const NAME_MISSING = "Bitte einen Namen für den neuen Scan eingeben. Abhilfe: z. B. „Wohnung EG“.";

interface ScanSummary {
  id: string;
  name: string;
  flights: number;
}

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`#${id} missing in upload.html`);
  return node as T;
}

const ui = {
  form: el<HTMLFormElement>("upload-form"),
  scanSelect: el<HTMLSelectElement>("scan-select"),
  newScan: el<HTMLDivElement>("new-scan"),
  scanName: el<HTMLInputElement>("scan-name"),
  videoInput: el<HTMLInputElement>("video-input"),
  start: el<HTMLButtonElement>("start-button"),
  pause: el<HTMLButtonElement>("pause-button"),
  progressPanel: el<HTMLElement>("progress-panel"),
  progress: el<HTMLProgressElement>("upload-progress"),
  status: el<HTMLParagraphElement>("upload-status"),
  error: el<HTMLDivElement>("upload-error"),
  errorText: el<HTMLParagraphElement>("upload-error-text"),
  errorHints: el<HTMLUListElement>("upload-error-hints"),
  flightsPanel: el<HTMLElement>("flights-panel"),
  flightList: el<HTMLUListElement>("flight-list"),
  flightsEmpty: el<HTMLParagraphElement>("flights-empty"),
  processActions: el<HTMLParagraphElement>("process-actions"),
  processLink: el<HTMLAnchorElement>("process-link"),
};

// source code notice (KAN-74, AGPL-3.0 section 13), as on the viewer page
const about = aboutView(__BUILD_INFO__);
el<HTMLParagraphElement>("about-license").textContent = about.licenseText;
el<HTMLParagraphElement>("about-version").textContent = about.versionText;
Object.assign(el<HTMLAnchorElement>("source-link"), { textContent: about.linkText, href: about.href });

let controller: AbortController | null = null;
let wakeLock: WakeLockSentinel | null = null;

function setState(state: "idle" | "uploading" | "paused" | "done" | "error"): void {
  document.body.dataset["state"] = state;
  const busy = state === "uploading";
  ui.scanSelect.disabled = busy;
  ui.scanName.disabled = busy;
  ui.videoInput.disabled = busy;
  ui.start.hidden = busy || state === "paused";
  ui.pause.hidden = !(busy || state === "paused");
  ui.pause.textContent = state === "paused" ? "Fortsetzen" : "Pausieren";
  updateStart();
}

function updateStart(): void {
  ui.start.disabled = !ui.scanSelect.value || !ui.videoInput.files?.length;
}

function showError(message: string, hints: readonly string[] = []): void {
  ui.errorText.textContent = message;
  ui.errorHints.replaceChildren(
    ...hints.map((hint) => Object.assign(document.createElement("li"), { textContent: hint })),
  );
  ui.error.hidden = false;
}

function clearError(): void {
  ui.error.hidden = true;
}

function storage(): Storage | null {
  try {
    return window.localStorage;
  } catch {
    return null; // blocked: uploads still work, but cannot resume after a reload
  }
}

const memory = new Map<string, string>();
const store = storage() ?? {
  getItem: (key: string) => memory.get(key) ?? null,
  setItem: (key: string, value: string) => void memory.set(key, value),
  removeItem: (key: string) => void memory.delete(key),
};

async function getJson<T>(url: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch {
    throw new UploadError(SERVER_UNREACHABLE, null, [], true);
  }
  if (!response.ok) throw await apiError(response);
  return (await response.json()) as T;
}

async function loadScans(select?: string): Promise<void> {
  const scans = await getJson<ScanSummary[]>("/api/scans");
  const options = scans.map((scan) => new Option(`${scan.name} (${scan.flights} Flüge)`, scan.id));
  options.push(new Option("Neuen Scan anlegen …", NEW_SCAN));
  ui.scanSelect.replaceChildren(...options);
  const remembered = select ?? new URLSearchParams(window.location.search).get("scan");
  ui.scanSelect.value = scans.some((s) => s.id === remembered) ? (remembered ?? "") : (scans[0]?.id ?? NEW_SCAN);
  await scanChanged();
}

async function scanChanged(): Promise<void> {
  const scanId = ui.scanSelect.value;
  ui.newScan.hidden = scanId !== NEW_SCAN;
  updateStart();
  if (!scanId || scanId === NEW_SCAN) {
    ui.flightsPanel.hidden = true;
    return;
  }
  await showFlights(scanId);
}

async function showFlights(scanId: string): Promise<void> {
  const flights = await getJson<Flight[]>(`/api/scans/${encodeURIComponent(scanId)}/flights`);
  ui.flightList.replaceChildren(
    ...flights.map((flight) => {
      const item = document.createElement("li");
      item.dataset["flight"] = flight.id;
      item.textContent = flightSummary(flight);
      return item;
    }),
  );
  ui.flightsEmpty.hidden = flights.length > 0;
  // one tap from the upload to the 3D model (KAN-53)
  ui.processActions.hidden = flights.length === 0;
  ui.processLink.href = processHref(scanId);
  ui.flightsPanel.hidden = false;
}

async function ensureScan(): Promise<string> {
  if (ui.scanSelect.value !== NEW_SCAN) return ui.scanSelect.value;
  const name = ui.scanName.value.trim();
  if (!name) throw new UploadError(NAME_MISSING, null, [], false);
  const scan = await getJson<{ id: string }>("/api/scans", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  await loadScans(scan.id);
  return scan.id;
}

async function keepScreenOn(on: boolean): Promise<void> {
  try {
    if (on && !wakeLock && "wakeLock" in navigator) wakeLock = await navigator.wakeLock.request("screen");
    if (!on && wakeLock) {
      await wakeLock.release();
      wakeLock = null;
    }
  } catch {
    wakeLock = null; // optional: without it the phone may sleep, the upload then resumes
  }
}

async function upload(): Promise<void> {
  const file = ui.videoInput.files?.[0];
  if (!file) return;
  following?.abort(); // a new upload replaces the display of a pending one
  ui.processLink.textContent = "Verarbeiten";
  clearError();
  setState("uploading");
  ui.progressPanel.hidden = false;
  ui.status.textContent = PREPARING;
  // no silent waiting (KAN-85): still preparing after STALL_MS means the server does not answer
  const preparing = setTimeout(() => {
    if (ui.status.textContent === PREPARING) ui.status.textContent = PREPARING_STALLED;
  }, STALL_MS);
  controller = new AbortController();
  const meter = new RateMeter(RATE_WINDOW_MS);
  await keepScreenOn(true);
  try {
    const scanId = await ensureScan();
    const flight = await uploadFlight({
      scanId,
      file,
      fetch: (input, init) => fetch(input, init),
      sendChunk: xhrSender(), // progress within a chunk, not only every 8 MiB
      store,
      signal: controller.signal,
      onResume: (offset) => {
        ui.status.textContent = `Angefangener Upload gefunden, weiter bei ${formatBytes(offset)}.`;
      },
      onRetry: (attempt, delayMs, failure) => {
        meter.reset();
        const reason = failure.stalled ? `Keine Übertragung seit ${STALL_MS / 1000} s` : "Verbindung unterbrochen";
        ui.status.textContent = `${reason}. Neuer Versuch ${attempt} in ${formatDuration(delayMs / 1000)} …`;
      },
      onProgress: ({ sent, total }) => {
        meter.add(performance.now(), sent);
        ui.progress.value = total ? sent / total : 0;
        const rate = meter.bytesPerSecond();
        const eta = meter.etaSeconds(total - sent);
        const percent = Math.floor((100 * sent) / total);
        const parts = [`${percent} %`, `${formatBytes(sent)} von ${formatBytes(total)}`];
        if (rate !== null) parts.push(`${formatBytes(rate)}/s`, `noch ca. ${formatDuration(eta ?? Number.NaN)}`);
        if (sent > 0 || rate !== null) ui.status.textContent = parts.join(" · ");
      },
    });
    ui.videoInput.value = "";
    setState("done");
    if (isPending(flight)) {
      ui.status.textContent = PENDING;
      void followPending(scanId, flight.uploadId, storageKey(scanId, file));
      return;
    }
    ui.status.textContent = `Fertig: Flug ${flight.id} (${flight.source_name}) ist im Scan.`;
    await loadScans(scanId);
  } catch (err) {
    if (err instanceof UploadPaused) {
      ui.status.textContent = `Pausiert bei ${Math.floor(ui.progress.value * 100)} %.`;
      setState("paused");
    } else if (err instanceof UploadError) {
      showError(err.message, err.hints);
      // a network failure keeps the upload: "Fortsetzen" continues it
      setState(err.retryable ? "paused" : "error");
    } else {
      showError(err instanceof Error ? err.message : String(err));
      setState("error");
    }
  } finally {
    clearTimeout(preparing);
    controller = null;
    await keepScreenOn(false);
  }
}

/** Follow a pending upload (KAN-90) until its flight is in the scan, then offer reprocessing. */
let following: AbortController | null = null;

async function followPending(scanId: string, uploadId: string, key: string): Promise<void> {
  following?.abort();
  const watch = (following = new AbortController());
  try {
    const flight = await waitForFlight({ scanId, uploadId, fetch: (input, init) => fetch(input, init), signal: watch.signal });
    store.removeItem(key);
    if (watch.signal.aborted) return;
    ui.status.textContent =
      `Flug ${flight.id} (${flight.source_name}) ist jetzt im Scan. ` +
      "Damit er ins 3D-Modell eingeht, den Scan erneut verarbeiten.";
    await loadScans(scanId);
    ui.processLink.textContent = "Erneut verarbeiten";
  } catch (err) {
    if (err instanceof UploadPaused || watch.signal.aborted) return;
    if (err instanceof UploadError) {
      store.removeItem(key);
      showError(err.message, err.hints);
    } else showError(err instanceof Error ? err.message : String(err));
    setState("error");
  } finally {
    if (following === watch) following = null;
  }
}

ui.scanSelect.addEventListener("change", () => {
  scanChanged().catch((err: unknown) => showError(err instanceof Error ? err.message : String(err)));
});
ui.videoInput.addEventListener("change", () => {
  clearError();
  ui.progressPanel.hidden = true;
  setState("idle");
});
ui.form.addEventListener("submit", (event) => {
  event.preventDefault();
  void upload();
});
ui.pause.addEventListener("click", () => {
  if (controller) controller.abort();
  else void upload();
});
window.addEventListener("beforeunload", (event) => {
  if (controller) event.preventDefault(); // the upload can be resumed, but warn anyway
});

loadScans().catch((err: unknown) => {
  if (err instanceof UploadError) showError(err.message, err.hints);
  else showError(SERVER_UNREACHABLE);
});
