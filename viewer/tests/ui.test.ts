// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FOREIGN_URL, NO_SCENE, WEBGL2_MISSING, loadFailed, progressFraction, progressText } from "../src/loading";
import { DEFAULT_QUALITY, DEFAULT_SCENE, parseParams, sameOrigin } from "../src/params";
import { ACCEPTED_NOTE, parseQuality, qualityView } from "../src/quality";
import { hasWebGL2 } from "../src/webgl";

describe("loading indicator and WebGL2 fallback (AC 3)", () => {
  it("shows percent and size while loading", () => {
    /** Given 12.3 of 29.1 MB loaded, When the text is built, Then it shows percent and MB in German. */
    const mb = 1024 * 1024;
    expect(progressText(12.3 * mb, 29.1 * mb)).toBe("Szene wird geladen … 42 % (12,3 von 29,1 MB)");
    expect(progressText(2 * mb, null)).toBe("Szene wird geladen … 2,0 MB");
    expect(progressFraction(5, 10)).toBe(0.5);
    expect(progressFraction(5, null)).toBeNull();
    expect(progressFraction(20, 10)).toBe(1);
  });

  it("detects missing WebGL2", () => {
    expect(hasWebGL2(() => ({ getContext: () => ({}) }))).toBe(true);
    expect(hasWebGL2(() => ({ getContext: () => null }))).toBe(false);
    expect(
      hasWebGL2(() => {
        throw new Error("no canvas");
      }),
    ).toBe(false);
  });

  it("gives cause and remedy in the messages", () => {
    for (const text of [WEBGL2_MISSING, NO_SCENE, FOREIGN_URL, loadFailed("HTTP 404")]) {
      expect(text).toMatch(/Abhilfe/);
    }
    expect(loadFailed("HTTP 404")).toContain("HTTP 404");
  });
});

const BASE = "http://192.168.1.20:4173/viewer/index.html";

describe("URL parameters", () => {
  it("never loads scene or quality from another host (offline rule)", () => {
    /** Given ?scene=https://other.example/x.spz, When parsed, Then it is ignored and flagged. */
    const p = parseParams("?scene=https://other.example/x.spz&quality=//cdn.example/m.json", BASE);
    expect(p.scene).toBe(DEFAULT_SCENE);
    expect(p.quality).toBe(DEFAULT_QUALITY);
    expect(p.foreignUrl).toBe(true);
    expect(sameOrigin("/scan/a.spz", BASE)).toBe("/scan/a.spz");
    expect(sameOrigin("http://192.168.1.20:4173/a.spz", BASE)).toBe("http://192.168.1.20:4173/a.spz");
    expect(sameOrigin("http://192.168.1.20:9999/a.spz", BASE)).toBeNull();
  });

  it("defaults to the scan layout next to the page and orbit mode", () => {
    expect(parseParams("", BASE)).toEqual({
      scene: DEFAULT_SCENE,
      quality: DEFAULT_QUALITY,
      sceneGiven: false,
      mode: "orbit",
      stats: false,
      foreignUrl: false,
      render: "auto",
      renderUnknown: null,
      budget: null,
      dpr: null,
      bench: false,
      target: null,
      asOf: null,
      state: "",
      preview: false,
    });
  });

  it("reads scene, quality, mode and stats", () => {
    const p = parseParams("?scene=a/b.spz&quality=m.json&mode=walk&stats=1", BASE);
    expect(p).toMatchObject({ scene: "a/b.spz", quality: "m.json", sceneGiven: true, mode: "walk", stats: true });
    expect(parseParams("?stats=0", BASE).stats).toBe(false);
    expect(parseParams("?stats", BASE).stats).toBe(true);
  });

  it("reads the performance switches (KAN-87)", () => {
    /** Given render, budget, dpr and bench in the URL, When parsed, Then valid values are taken and invalid ones fall back. */
    expect(parseParams("?render=max&budget=300000&dpr=1.5&bench=1", BASE)).toMatchObject({
      render: "max",
      budget: 300_000,
      dpr: 1.5,
      bench: true,
    });
    expect(parseParams("?render=fast&budget=abc&dpr=9", BASE)).toMatchObject({ render: "auto", budget: null, dpr: 3 });
    // a typo falls back to auto and is kept for the report (KAN-95: `render=1` instead of `max`)
    expect(parseParams("?render=1", BASE)).toMatchObject({ render: "auto", renderUnknown: "1" });
    expect(parseParams("?render=max", BASE).renderUnknown).toBeNull();
    expect(parseParams("?render=auto", BASE).renderUnknown).toBeNull();
    expect(parseParams("?budget=10&dpr=0.1", BASE)).toMatchObject({ budget: 10_000, dpr: 0.5 });
    expect(parseParams("?target=60", BASE).target).toBe(60);
    expect(parseParams("?target=0", BASE).target).toBe(0.1); // KAN-95, clamped to 0.1-120
    // the bench shows its numbers, so it switches the fps overlay on as well
    expect(parseParams("?bench=1", BASE).stats).toBe(true);
  });
});

describe("quality ampel ([PM] AC: KAN-34 report as traffic light with hints)", () => {
  const manifest = {
    stage: "ingest",
    metrics: {
      quality: {
        overall: "gelb",
        flights: { f01: "grün", f02: "gelb" },
        hints: ["Langsamer bewegen.", "Licht einschalten."],
      },
    },
  };

  it("reads metrics.quality from ingest/manifest.json", () => {
    /** Given an ingest manifest with a yellow scan, When parsed, Then light, flights and hints are shown. */
    const view = qualityView(parseQuality(manifest)!);
    expect(view.light).toBe("gelb");
    expect(view.cssClass).toBe("yellow");
    expect(view.title).toBe("Aufnahmequalität eingeschränkt");
    expect(view.flights.map((f) => f.label)).toEqual(["Flug f01: grün", "Flug f02: gelb"]);
    expect(view.hints).toEqual(["Langsamer bewegen.", "Licht einschalten."]);
  });

  it("lists no flights for a single flight and no hints when green", () => {
    const view = qualityView({ overall: "grün", flights: { f01: "grün" }, hints: ["x"], accepted: false });
    expect(view.flights).toEqual([]);
    expect(view.hints).toEqual([]);
    expect(view.cssClass).toBe("green");
  });

  it("returns null without a valid report", () => {
    expect(parseQuality(null)).toBeNull();
    expect(parseQuality({ metrics: {} })).toBeNull();
    expect(parseQuality({ metrics: { quality: { overall: "blau" } } })).toBeNull();
    expect(parseQuality({ metrics: { quality: { overall: "rot" } } })).toEqual({ overall: "rot", flights: {}, hints: [], accepted: false });
  });

  it("notes a red ampel that was processed anyway (KAN-99)", () => {
    /** Given a red report accepted by the pilot, When shown, Then a note says it was processed anyway. */
    const accepted = qualityView(parseQuality({ metrics: { quality: { overall: "rot", hints: ["Licht an."], accepted: true } } })!);
    const refused = qualityView(parseQuality({ metrics: { quality: { overall: "rot", hints: ["Licht an."] } } })!);
    expect(accepted.note).toBe(ACCEPTED_NOTE);
    expect(accepted.hints).toEqual(["Licht an."]);
    expect(refused.note).toBeNull();
  });
});
