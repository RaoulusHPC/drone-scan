// SPDX-License-Identifier: AGPL-3.0-or-later
// Scan overview of the PWA (KAN-55, US-040): all scans with status, date, disk usage and notes;
// rename, edit notes, delete (after a confirmation dialog) and remove intermediate results
// (KAN-64). Talks to GET/PATCH/DELETE /api/scans; the pure helpers are in src/scans-view.ts.

import "./style.css";
import "./upload.css";
import "./scans.css";
import { aboutView } from "./about";
import { expiryText, pairingAvailable, registerServiceWorker, svgImageSource } from "./pwa";
import {
  CLEANUP_CONSEQUENCE,
  type CleanupResult,
  type FlightSummary,
  NAME_MAX,
  NOTES_MAX,
  type ScanSummary,
  DELETE_BUSY_HINT,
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
  formatSize,
  removeFlightText,
  statusText,
  statusTone,
  totalText,
  uploadHref,
  walkthroughHref,
} from "./scans-view";
import { isOlderModel, modelBadge, modelHref, olderModelText } from "./model-view";
import { processHref } from "./process-view";
import { UploadError, apiError } from "./upload-client";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

const SERVER_UNREACHABLE =
  "Der drone-scan-Server ist nicht erreichbar. Abhilfe: auf dem Laptop `drone-scan serve` starten " +
  "und die Seite neu laden.";

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`#${id} missing in scans.html`);
  return node as T;
}

const ui = {
  list: el<HTMLUListElement>("scan-list"),
  loading: el<HTMLParagraphElement>("scans-loading"),
  empty: el<HTMLParagraphElement>("scans-empty"),
  total: el<HTMLParagraphElement>("scans-total"),
  error: el<HTMLDivElement>("scans-error"),
  errorText: el<HTMLParagraphElement>("scans-error-text"),
  errorHints: el<HTMLUListElement>("scans-error-hints"),
  dialog: el<HTMLDialogElement>("delete-dialog"),
  dialogText: el<HTMLParagraphElement>("delete-text"),
  dialogName: el<HTMLInputElement>("delete-name"),
  dialogConfirm: el<HTMLButtonElement>("delete-confirm"),
  notice: el<HTMLParagraphElement>("scans-notice"),
  flightDialog: el<HTMLDialogElement>("flight-dialog"),
  flightText: el<HTMLParagraphElement>("flight-text"),
  cleanupDialog: el<HTMLDialogElement>("cleanup-dialog"),
  cleanupText: el<HTMLParagraphElement>("cleanup-text"),
};
el<HTMLParagraphElement>("cleanup-consequence").textContent = CLEANUP_CONSEQUENCE;

// source code notice (KAN-74, AGPL-3.0 section 13), as on the other pages
const about = aboutView(__BUILD_INFO__);
el<HTMLParagraphElement>("about-license").textContent = about.licenseText;
el<HTMLParagraphElement>("about-version").textContent = about.versionText;
Object.assign(el<HTMLAnchorElement>("source-link"), { textContent: about.linkText, href: about.href });

let scans: ScanSummary[] = [];
/** Result line of the last cleanup per scan, shown again after the list is re-rendered. */
const cleaned = new Map<string, string>();

function showError(err: unknown): void {
  const known = err instanceof UploadError;
  ui.errorText.textContent = known ? err.message : SERVER_UNREACHABLE;
  ui.errorHints.replaceChildren(
    ...(known ? err.hints : []).map((hint) => Object.assign(document.createElement("li"), { textContent: hint })),
  );
  ui.error.hidden = false;
}

function clearError(): void {
  ui.error.hidden = true;
  ui.notice.hidden = true;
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

function scanUrl(id: string): string {
  return `/api/scans/${encodeURIComponent(id)}`;
}

function node<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  props: Partial<HTMLElementTagNameMap[K]> = {},
  ...children: (Node | string)[]
): HTMLElementTagNameMap[K] {
  const element = Object.assign(document.createElement(tag), props);
  element.append(...children);
  return element;
}

function card(scan: ScanSummary): HTMLLIElement {
  const item = node("li", { className: "scan-card" });
  item.dataset["scan"] = scan.id;

  const badge = node("span", { className: "badge", textContent: statusText(scan.status) });
  badge.dataset["tone"] = statusTone(scan.status);
  badge.dataset["status"] = scan.status;
  const meta = node("p", {
    className: "scan-meta",
    textContent: `Angelegt ${formatDate(scan.created)} · ${flightsText(scan.flights)} · ${formatSize(scan.size_bytes)}`,
  });
  const notes = node("p", { className: "notes-preview", textContent: scan.notes, hidden: !scan.notes });
  const older = isOlderModel(scan.model, scan.status) ? scan.model : null;
  const modelLine = node("p", { className: "model-note", textContent: older ? olderModelText(older.finished, scan.status) : "", hidden: !older });

  const actions = node("div", { className: "actions" });
  if (scan.status === "ready") {
    const href = scan.model ? modelHref(scan.id, scan.model) : walkthroughHref(scan.id);
    actions.append(node("a", { className: "button primary", href, textContent: "Begehung öffnen" }));
  }
  if (scan.status === "queued" || scan.status === "running") {
    actions.append(node("a", { className: "button primary", href: processHref(scan.id), textContent: "Fortschritt ansehen" }));
  } else if (scan.status !== "empty" && scan.status !== "ready") {
    actions.append(node("a", { className: "button primary", href: processHref(scan.id), textContent: "Verarbeiten" }));
  }
  if (older) {
    actions.append(node("a", { className: "button last-model", href: modelHref(scan.id, older, scan.status), textContent: "Letzten Stand öffnen" }));
  }
  actions.append(node("a", { className: "button", href: uploadHref(scan.id), textContent: "Video hochladen" }));
  const remove = node("button", { type: "button", className: "button danger delete-button", textContent: "Löschen" });
  remove.disabled = !canDelete(scan.status);
  remove.title = remove.disabled ? DELETE_BUSY_HINT : "";
  remove.addEventListener("click", () => confirmDelete(scan));
  actions.append(remove);

  const header = node("header", {}, node("h2", { textContent: scan.name }), badge);
  const previewText = modelBadge(scan.model);
  if (previewText) {
    // the model in the walkthrough is a quick preview (KAN-100)
    const preview = node("span", { className: "badge preview-badge", textContent: previewText });
    preview.dataset["tone"] = "idle";
    header.append(preview);
  }
  item.append(header, meta, notes, modelLine, actions, editor(scan), flightsPanel(scan), cleanupPanel(scan));
  return item;
}

/** Rename and notes, folded away under "Bearbeiten". */
function editor(scan: ScanSummary): HTMLDetailsElement {
  const nameId = `name-${scan.id}`;
  const notesId = `notes-${scan.id}`;
  const name = node("input", { id: nameId, className: "name-input", type: "text", value: scan.name, maxLength: NAME_MAX, required: true, autocomplete: "off" });
  const notes = node("textarea", { id: notesId, className: "notes-input", value: scan.notes, maxLength: NOTES_MAX, placeholder: "z. B. Kunde, Termin, Besonderheiten" });
  const save = node("button", { type: "submit", className: "button primary", textContent: "Speichern" });
  const state = node("span", { className: "save-state", role: "status" });
  const form = node(
    "form",
    {},
    node("label", { htmlFor: nameId, textContent: "Name" }),
    name,
    node("label", { htmlFor: notesId, textContent: "Notizen" }),
    notes,
    node("div", { className: "actions" }, save, state),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const changes: { name?: string; notes?: string } = {};
    if (name.value.trim() !== scan.name) changes.name = name.value;
    if (notes.value.trim() !== scan.notes) changes.notes = notes.value;
    if (!name.value.trim()) {
      state.textContent = "Der Name darf nicht leer sein.";
      return;
    }
    if (Object.keys(changes).length === 0) {
      state.textContent = "Keine Änderungen.";
      return;
    }
    save.disabled = true;
    state.textContent = "Wird gespeichert …";
    void saveScan(scan.id, changes)
      .then(() => clearError())
      .catch((err: unknown) => {
        state.textContent = "";
        showError(err);
      })
      .finally(() => {
        save.disabled = false;
      });
  });
  return node("details", { className: "editor" }, node("summary", { textContent: "Umbenennen / Notizen" }), form);
}

/** The videos of the scan, loaded when "Videos" is opened; each can be removed (KAN-83). */
function flightsPanel(scan: ScanSummary): HTMLDetailsElement {
  const list = node("ul", { className: "flight-list" });
  list.setAttribute("aria-label", "Videos");
  const state = node("p", { className: "flight-state", role: "status" });
  const panel = node("details", { className: "flights" }, node("summary", { textContent: "Videos verwalten" }), state, list);
  if (scan.flights === 0) panel.hidden = true;
  panel.addEventListener("toggle", () => {
    if (panel.open) void showFlights(scan, list, state);
  });
  return panel;
}

async function showFlights(scan: ScanSummary, list: HTMLUListElement, state: HTMLElement): Promise<void> {
  state.textContent = "Videos werden geladen …";
  try {
    const flights = (await (await request(`${scanUrl(scan.id)}/flights`)).json()) as FlightSummary[];
    state.textContent = flights.length === 0 ? "Keine Videos." : "";
    list.replaceChildren(
      ...flights.map((flight) => {
        const remove = node("button", { type: "button", className: "button danger remove-flight", textContent: "Flug entfernen" });
        remove.disabled = !canRemoveFlight(scan.status);
        remove.title = remove.disabled ? "Während der Verarbeitung nicht möglich. Abhilfe: Verarbeitung abwarten oder abbrechen." : "";
        remove.addEventListener("click", () => confirmRemoveFlight(scan, flight, flights.length - 1));
        const item = node("li", {}, node("span", { className: "flight-name", textContent: flightLabel(flight) }), remove);
        item.dataset["flight"] = flight.id;
        return item;
      }),
    );
  } catch (err) {
    state.textContent = "";
    showError(err);
  }
}

function confirmRemoveFlight(scan: ScanSummary, flight: FlightSummary, remaining: number): void {
  ui.flightText.textContent = removeFlightText(flight, remaining);
  ui.flightDialog.returnValue = "";
  ui.flightDialog.onclose = () => {
    if (ui.flightDialog.returnValue === "remove") void removeFlight(scan.id, flight.id);
  };
  ui.flightDialog.showModal();
}

async function removeFlight(scanId: string, flightId: string): Promise<void> {
  clearError();
  try {
    await request(flightUrl(scanId, flightId), { method: "DELETE" });
  } catch (err) {
    showError(err);
    return;
  }
  try {
    // status, flight count and size changed: take the card from the server
    scans = (await (await request("/api/scans")).json()) as ScanSummary[];
    render();
    document.querySelector<HTMLDetailsElement>(`li[data-scan="${CSS.escape(scanId)}"] details.flights`)?.setAttribute("open", "");
  } catch (err) {
    showError(err);
  }
}

/** Storage cleanup (KAN-64): the dry run is loaded when the panel opens, so the space and the
 *  consequence are shown before anything is deleted. */
function cleanupPanel(scan: ScanSummary): HTMLDetailsElement {
  const result = node("p", { className: "cleanup-result", role: "status", textContent: cleaned.get(scan.id) ?? "" });
  const plan = node("p", { className: "cleanup-plan" });
  const button = node("button", { type: "button", className: "button danger cleanup-button", textContent: "Zwischenstände löschen", hidden: true });
  const panel = node("details", { className: "cleanup" }, node("summary", { textContent: "Speicher aufräumen" }), result, plan, button);
  if (scan.flights === 0) panel.hidden = true;
  panel.addEventListener("toggle", () => {
    if (panel.open) void showCleanup(scan, plan, button);
  });
  return panel;
}

async function showCleanup(scan: ScanSummary, plan: HTMLElement, button: HTMLButtonElement): Promise<void> {
  plan.textContent = "Wird berechnet …";
  button.hidden = true;
  try {
    const dry = (await (await request(`${scanUrl(scan.id)}/cleanup`)).json()) as CleanupResult;
    plan.textContent = cleanupPlanText(dry);
    button.hidden = dry.freed_bytes === 0;
    button.disabled = !canClean(scan.status);
    button.title = button.disabled ? "Während der Verarbeitung nicht möglich. Abhilfe: Verarbeitung abwarten oder abbrechen." : "";
    button.onclick = () => confirmCleanup(scan, dry);
  } catch (err) {
    plan.textContent = "";
    showError(err);
  }
}

function confirmCleanup(scan: ScanSummary, dry: CleanupResult): void {
  ui.cleanupText.textContent = `„${scan.name}“: ${cleanupPlanText(dry)}`;
  ui.cleanupDialog.returnValue = "";
  ui.cleanupDialog.onclose = () => {
    if (ui.cleanupDialog.returnValue === "clean") void cleanScan(scan.id);
  };
  ui.cleanupDialog.showModal();
}

async function cleanScan(scanId: string): Promise<void> {
  clearError();
  try {
    const result = (await (await request(`${scanUrl(scanId)}/cleanup`, { method: "POST" })).json()) as CleanupResult;
    cleaned.set(scanId, cleanedText(result));
    // the size changed: take the card from the server
    scans = (await (await request("/api/scans")).json()) as ScanSummary[];
    render();
    document.querySelector<HTMLDetailsElement>(`li[data-scan="${CSS.escape(scanId)}"] details.cleanup`)?.setAttribute("open", "");
  } catch (err) {
    showError(err);
  }
}

async function saveScan(id: string, changes: { name?: string; notes?: string }): Promise<void> {
  const response = await request(scanUrl(id), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  const updated = (await response.json()) as ScanSummary;
  scans = scans.map((scan) => (scan.id === id ? updated : scan));
  const old = ui.list.querySelector<HTMLLIElement>(`li[data-scan="${CSS.escape(id)}"]`);
  const fresh = card(updated);
  const state = fresh.querySelector<HTMLElement>(".save-state");
  if (state) state.textContent = "Gespeichert.";
  fresh.querySelector("details")?.setAttribute("open", "");
  old?.replaceWith(fresh);
}

function confirmDelete(scan: ScanSummary): void {
  ui.dialogText.textContent = `„${scan.name}“ (${flightsText(scan.flights)}, ${formatSize(scan.size_bytes)}) wird gelöscht.`;
  ui.dialogName.value = "";
  ui.dialogConfirm.disabled = true;
  ui.dialogName.oninput = () => {
    ui.dialogConfirm.disabled = !deleteConfirmed(ui.dialogName.value, scan.name);
  };
  ui.dialog.returnValue = "";
  ui.dialog.onclose = () => {
    // checked again: Enter in the name field submits the form with the first button's value
    if (ui.dialog.returnValue === "delete" && deleteConfirmed(ui.dialogName.value, scan.name)) {
      void deleteScan(scan);
    }
  };
  ui.dialog.showModal();
}

async function deleteScan(scan: ScanSummary): Promise<void> {
  clearError();
  try {
    const record = (await (await request(scanUrl(scan.id), { method: "DELETE" })).json()) as DeletionRecord;
    ui.notice.textContent = deletedText(scan.name, record);
    ui.notice.hidden = false;
    drop(scan.id);
  } catch (err) {
    // the scan is out of the workspace already; the next server start removes any rest
    if (err instanceof UploadError && DELETED_ANYWAY.has(err.code ?? "")) drop(scan.id);
    showError(err);
  }
}

/** Failures after which the scan is out of the workspace anyway (KAN-63). */
const DELETED_ANYWAY = new Set(["server.scan_delete_incomplete", "server.deletion_log_failed"]);

function drop(id: string): void {
  scans = scans.filter((entry) => entry.id !== id);
  cleaned.delete(id);
  render();
}

function render(): void {
  ui.list.replaceChildren(...scans.map(card));
  ui.empty.hidden = scans.length > 0;
  ui.total.textContent = scans.length > 0 ? totalText(scans) : "";
}

async function load(): Promise<void> {
  try {
    scans = (await (await request("/api/scans")).json()) as ScanSummary[];
    render();
    document.body.dataset["state"] = "ready";
  } catch (err) {
    showError(err);
    document.body.dataset["state"] = "error";
  } finally {
    ui.loading.hidden = true;
  }
}

// --- pairing a phone (KAN-54): QR code from POST /api/lan/pairing, loopback only -----------
const pairing = {
  section: el<HTMLElement>("pairing"),
  button: el<HTMLButtonElement>("pairing-button"),
  code: el<HTMLElement>("pairing-code"),
  qr: el<HTMLImageElement>("pairing-qr"),
  expiry: el<HTMLElement>("pairing-expiry"),
};

async function showPairing(): Promise<void> {
  try {
    const offer = (await (await request("/api/lan/pairing", { method: "POST" })).json()) as {
      qr_svg: string;
      expires: string;
    };
    clearError();
    pairing.qr.src = svgImageSource(offer.qr_svg);
    pairing.expiry.textContent = expiryText(offer.expires);
    pairing.code.hidden = false;
  } catch (err) {
    showError(err);
  }
}

async function offerPairing(): Promise<void> {
  try {
    const health = (await (await fetch("/api/health")).json()) as { lan?: unknown };
    pairing.section.hidden = !pairingAvailable(health, location.hostname);
  } catch {
    // no server: the scan list shows the error
  }
}

pairing.button.addEventListener("click", () => void showPairing());

void load();
void offerPairing();
