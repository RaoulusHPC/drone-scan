// SPDX-License-Identifier: AGPL-3.0-or-later
// Pre-flight capture guide page of the PWA (KAN-66, US-051): checklist to tick and the flight
// pattern, both from GET /api/capture-guide. Ticks and the last guide stay on this device
// (localStorage), so the page also works in the flat without the server.

import "./style.css";
import "./upload.css";
import "./guide.css";
import { aboutView } from "./about";
import {
  type CaptureGuide,
  GUIDE_KEY,
  TICKS_KEY,
  parseGuide,
  parseSaved,
  parseTicks,
  patternLabels,
  progressText,
  savedText,
} from "./guide-view";
import { registerServiceWorker } from "./pwa";
import { UploadError, apiError } from "./upload-client";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

const SERVER_UNREACHABLE =
  "Der drone-scan-Server ist nicht erreichbar und auf diesem Gerät ist noch keine Checkliste " +
  "gespeichert.";
const UNREACHABLE_HINTS = [
  "Abhilfe: auf dem Laptop `drone-scan serve` starten und die Seite neu laden.",
  "Die Seite einmal mit erreichbarem Server öffnen, dann steht die Checkliste auch ohne Server bereit.",
];
const OUTDATED_SERVER = "Der drone-scan-Server kennt die Checkliste noch nicht (älterer Stand).";
const INVALID_ANSWER = "Der Server hat keine gültige Checkliste geliefert.";
const INVALID_HINTS = ["Abhilfe: Server und App auf denselben Stand bringen (`make setup`) und die Seite neu laden."];

function el<T extends Element>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`#${id} missing in guide.html`);
  return node as unknown as T;
}

const ui = {
  loading: el<HTMLParagraphElement>("guide-loading"),
  saved: el<HTMLParagraphElement>("guide-saved"),
  error: el<HTMLDivElement>("guide-error"),
  errorText: el<HTMLParagraphElement>("guide-error-text"),
  errorHints: el<HTMLUListElement>("guide-error-hints"),
  content: el<HTMLElement>("guide-content"),
  checklist: el<HTMLUListElement>("checklist"),
  progress: el<HTMLParagraphElement>("guide-progress"),
  reset: el<HTMLButtonElement>("reset-button"),
  steps: el<HTMLOListElement>("pattern-steps"),
  labelWall: el<SVGTextElement>("label-wall"),
  labelSpeed: el<SVGTextElement>("label-speed"),
  labelTurn: el<SVGTextElement>("label-turn"),
};

// source code notice (KAN-74, AGPL-3.0 section 13), as on the other pages
const about = aboutView(__BUILD_INFO__);
el<HTMLParagraphElement>("about-license").textContent = about.licenseText;
el<HTMLParagraphElement>("about-version").textContent = about.versionText;
Object.assign(el<HTMLAnchorElement>("source-link"), { textContent: about.linkText, href: about.href });

// storage can be missing or blocked (private mode): the page works without it
function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // ticks are a convenience; without storage they last until the page is closed
  }
}

function showError(message: string, hints: readonly string[]): void {
  ui.errorText.textContent = message;
  ui.errorHints.replaceChildren(...hints.map((hint) => Object.assign(document.createElement("li"), { textContent: hint })));
  ui.error.hidden = false;
}

function render(guide: CaptureGuide): void {
  const ticks = parseTicks(read(TICKS_KEY), guide);
  const boxes: HTMLInputElement[] = [];
  const update = (): void => {
    ui.progress.textContent = progressText(ticks.size, guide.checklist.length);
    document.body.dataset["ready"] = String(ticks.size === guide.checklist.length);
  };
  ui.checklist.replaceChildren(
    ...guide.checklist.map((item) => {
      const box = Object.assign(document.createElement("input"), { type: "checkbox", checked: ticks.has(item.id) });
      box.id = `check-${item.id}`;
      box.addEventListener("change", () => {
        if (box.checked) ticks.add(item.id);
        else ticks.delete(item.id);
        write(TICKS_KEY, JSON.stringify([...ticks]));
        update();
      });
      boxes.push(box);
      const title = Object.assign(document.createElement("span"), { className: "item-title", textContent: item.title });
      const label = Object.assign(document.createElement("label"), { htmlFor: box.id });
      label.append(box, title);
      const details = document.createElement("ul");
      details.append(...item.details.map((text) => Object.assign(document.createElement("li"), { textContent: text })));
      const entry = document.createElement("li");
      entry.dataset["item"] = item.id;
      entry.append(label, details);
      return entry;
    }),
  );
  ui.reset.onclick = () => {
    ticks.clear();
    for (const box of boxes) box.checked = false;
    write(TICKS_KEY, "[]");
    update();
  };
  ui.steps.replaceChildren(
    ...guide.pattern.map((step) => {
      const entry = Object.assign(document.createElement("li"), { textContent: step.text });
      entry.dataset["step"] = step.id;
      return entry;
    }),
  );
  const labels = patternLabels(guide);
  ui.labelWall.textContent = labels.wall;
  ui.labelSpeed.textContent = labels.speed;
  ui.labelTurn.textContent = labels.turn;
  ui.content.hidden = false;
  update();
}

async function fetchGuide(): Promise<CaptureGuide> {
  let response: Response;
  try {
    response = await fetch("/api/capture-guide", { cache: "no-store" });
  } catch {
    throw new UploadError(SERVER_UNREACHABLE, null, UNREACHABLE_HINTS, true);
  }
  // a 5xx from a proxy without the server counts as unreachable, like a failed fetch; a server
  // before KAN-66 answers 404: both fall back to a saved copy (retryable)
  if (response.status >= 500) throw new UploadError(SERVER_UNREACHABLE, null, UNREACHABLE_HINTS, true);
  if (response.status === 404) throw new UploadError(OUTDATED_SERVER, null, INVALID_HINTS, true);
  if (!response.ok) throw await apiError(response);
  const guide = parseGuide(await response.json().catch(() => null));
  if (!guide) throw new UploadError(INVALID_ANSWER, null, INVALID_HINTS, false);
  return guide;
}

async function load(): Promise<void> {
  try {
    const guide = await fetchGuide();
    write(GUIDE_KEY, JSON.stringify({ saved: new Date().toISOString(), guide }));
    render(guide);
    document.body.dataset["state"] = "live";
  } catch (err) {
    const saved = err instanceof UploadError && err.retryable ? parseSaved(read(GUIDE_KEY)) : null;
    if (saved) {
      ui.saved.textContent = savedText(saved.saved);
      ui.saved.hidden = false;
      render(saved.guide);
      document.body.dataset["state"] = "saved";
    } else {
      const known = err instanceof UploadError;
      showError(known ? err.message : SERVER_UNREACHABLE, known ? err.hints : UNREACHABLE_HINTS);
      document.body.dataset["state"] = "error";
    }
  } finally {
    ui.loading.hidden = true;
  }
}

void load();
