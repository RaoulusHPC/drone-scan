// SPDX-License-Identifier: AGPL-3.0-or-later
// DOM of the capture quality ampel (KAN-34), shared by the viewer (KAN-43) and the processing page
// (KAN-53). The display model comes from src/quality.ts.

import { parseQuality, qualityView } from "./quality";

function lamp(cssClass: string): HTMLSpanElement {
  const span = document.createElement("span");
  span.className = `lamp ${cssClass}`;
  span.setAttribute("aria-hidden", "true");
  return span;
}

/** Fills ``panel`` from a parsed `ingest/manifest.json`; hides it if there is no quality report. */
export function renderQuality(panel: HTMLDetailsElement, manifest: unknown): void {
  const q = parseQuality(manifest);
  if (!q) {
    panel.hidden = true;
    return;
  }
  const view = qualityView(q);
  const summary = document.createElement("summary");
  summary.append(lamp(view.cssClass), view.title);
  const body = document.createElement("div");
  if (view.note) {
    const note = document.createElement("p");
    note.className = "note";
    note.textContent = view.note;
    body.append(note);
  }
  if (view.flights.length > 0) {
    const flights = document.createElement("ul");
    flights.className = "flights";
    for (const f of view.flights) {
      const li = document.createElement("li");
      li.append(lamp(f.cssClass), f.label);
      flights.append(li);
    }
    body.append(flights);
  }
  if (view.hints.length > 0) {
    const hints = document.createElement("ul");
    hints.className = "hints";
    for (const h of view.hints) {
      const li = document.createElement("li");
      li.textContent = h;
      hints.append(li);
    }
    body.append(hints);
  } else {
    const ok = document.createElement("p");
    ok.textContent = "Keine Hinweise zur Aufnahme.";
    body.append(ok);
  }
  panel.replaceChildren(summary, body);
  panel.dataset["light"] = view.cssClass;
  panel.open = view.light !== "grün";
  panel.hidden = false;
}
