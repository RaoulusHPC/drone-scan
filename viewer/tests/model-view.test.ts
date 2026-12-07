// SPDX-License-Identifier: AGPL-3.0-or-later
// Last model stays walkable during a recomputation (KAN-91): links and "Stand vom" notes.
import { describe, expect, it } from "vitest";
import { PREVIEW_BADGE, PREVIEW_TEXT, asOfText, isOlderModel, modelBadge, modelHref, modelNote, olderModelText, viewerNote } from "../src/model-view";
import { parseParams } from "../src/params";

const MODEL = { version: "v20261204T204000000000Z-0123abcd", finished: "2026-12-04T20:40:00Z" };

function viewerParams(href: string) {
  const page = new URL(href, "http://127.0.0.1:5173/scans.html");
  return parseParams(page.search, page.href);
}

describe("published model (KAN-91)", () => {
  it("links the viewer to the immutable version of the model", () => {
    /** Given a ready scan with a published model, When the walkthrough link is built,
     *  Then scene and quality come from that version and no "Stand vom" is shown. */
    const params = viewerParams(modelHref("haus eg", MODEL));
    const base = "/api/scans/haus%20eg/model/v20261204T204000000000Z-0123abcd";
    expect(params.scene).toBe(`${base}/scene.spz`);
    expect(params.quality).toBe(`${base}/quality.json`);
    expect(params.foreignUrl).toBe(false);
    expect(params.asOf).toBeNull();
  });

  it("marks an older model with its date and the reason in the viewer", () => {
    /** Given a scan whose recomputation runs, When the link to the last model is built,
     *  Then the viewer gets the date and the state for its note. */
    const params = viewerParams(modelHref("haus-eg", MODEL, "running"));
    expect(params.asOf).toBe(MODEL.finished);
    expect(params.state).toBe("running");
    expect(olderModelText(params.asOf!, params.state, "Europe/Berlin")).toBe(
      "Stand vom 04.12.2026, 21:40 · Ein neues Modell wird berechnet.",
    );
  });

  it("ignores an invalid date", () => {
    expect(viewerParams("./?asof=gestern&state=running").asOf).toBeNull();
    expect(asOfText("gestern")).toBe("Älterer Stand");
  });

  it("explains why the model is older", () => {
    expect(modelNote("queued")).toBe("Ein neues Modell wird berechnet.");
    expect(modelNote("failed")).toBe("Die letzte Neuberechnung ist nicht fertig geworden.");
    expect(modelNote("cancelled")).toBe(modelNote("interrupted"));
    expect(modelNote("uploaded")).toBe("Neuere Videos sind darin noch nicht enthalten.");
  });

  it("offers the last model only if there is one and the scan is not ready", () => {
    /** AC 3: without a model everything stays as before. */
    expect(isOlderModel(null, "running")).toBe(false);
    expect(isOlderModel(undefined, "failed")).toBe(false);
    expect(isOlderModel(MODEL, "ready")).toBe(false);
    expect(isOlderModel(MODEL, "running")).toBe(true);
    expect(isOlderModel(MODEL, "queued")).toBe(true);
    expect(isOlderModel(MODEL, "failed")).toBe(true);
    expect(isOlderModel(MODEL, "empty")).toBe(false);
  });
});

describe("preview model (KAN-100)", () => {
  const PREVIEW = { ...MODEL, preview: true };

  it("marks a preview in the viewer, also without a date", () => {
    /** Given a ready scan whose model is a preview, When the walkthrough link is built,
     *  Then the viewer knows it is a preview and says so. */
    const params = viewerParams(modelHref("haus-eg", PREVIEW));
    expect(params.preview).toBe(true);
    expect(params.asOf).toBeNull();
    expect(viewerNote(params.asOf, params.state, params.preview)).toBe(PREVIEW_TEXT);
    expect(PREVIEW_TEXT).toMatch(/^Vorschau/);
  });

  it("combines the preview mark with the note of an older model", () => {
    const params = viewerParams(modelHref("haus-eg", PREVIEW, "running"));
    expect(viewerNote(params.asOf, params.state, params.preview, "Europe/Berlin")).toBe(
      "Vorschau · Stand vom 04.12.2026, 21:40 · Ein neues Modell wird berechnet.",
    );
  });

  it("puts a badge next to the scan status in the overview only for a preview", () => {
    expect(modelBadge(PREVIEW)).toBe(PREVIEW_BADGE);
    expect(PREVIEW_BADGE).toBe("Vorschau");
    expect(modelBadge(MODEL)).toBeNull();
    expect(modelBadge({ ...MODEL, preview: false })).toBeNull();
    expect(modelBadge(null)).toBeNull();
  });

  it("shows nothing for a full model and treats a missing flag as full", () => {
    const params = viewerParams(modelHref("haus-eg", MODEL));
    expect(params.preview).toBe(false);
    expect(viewerNote(params.asOf, params.state, params.preview)).toBeNull();
    expect(viewerParams("./?preview=0").preview).toBe(false);
  });
});
