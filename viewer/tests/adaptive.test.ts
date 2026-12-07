// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { AdaptiveQuality, DEFAULT_ADAPTIVE, type QualityLevel, optionsForTarget, robustWindow } from "../src/adaptive";
import { qualityLevels, renderSettings } from "../src/render";

const SPLATS = 538_000;
/** Ladder of a phone (pixel ratio 2 down to 1, then budgets 350 k at 538 k splats). */
const phoneLevels = (): QualityLevel[] =>
  qualityLevels(renderSettings({ render: "auto", budget: null, dpr: null }, { touch: true, devicePixelRatio: 3 }), SPLATS);

/** Frame time (s) of a device: base + perPixelSplat x ratio^2 x share of splats drawn. */
type Device = (level: QualityLevel) => number;
function device(base: number, perPixelSplat: number): Device {
  return ({ ratio, budget }) => base + perPixelSplat * ratio * ratio * (budget === null ? 1 : Math.min(budget, SPLATS) / SPLATS);
}

/** Runs `seconds` of moving frames; `extra(i)` adds time to frame i (hitches). Returns the levels seen. */
function run(q: AdaptiveQuality, d: Device, seconds: number, extra: (i: number) => number = () => 0, moving = true): number[] {
  const seen: number[] = [];
  for (let t = 0, i = 0; t < seconds; i++) {
    const dt = d(q.levels[q.level] as QualityLevel) + extra(i);
    q.update(dt, moving);
    seen.push(q.level);
    t += dt;
  }
  return seen;
}

const fpsAt = (q: AdaptiveQuality, d: Device): number => 1 / d(q.levels[q.level] as QualityLevel);

describe("qualityLevels (KAN-95)", () => {
  it("starts with full quality and ends with the smallest budget", () => {
    /** Given a phone, When the ladder is built, Then level 0 is all splats at ratio 2, the pixel ratio falls first, the budget last. */
    const levels = phoneLevels();
    expect(levels[0]).toEqual({ ratio: 2, budget: null });
    expect(levels.at(-1)).toEqual({ ratio: 1, budget: 350_000 });
    const ratios = levels.filter((l) => l.budget === null).map((l) => l.ratio);
    expect(ratios.at(-1)).toBe(1);
    for (let i = 1; i < ratios.length; i++) expect(ratios[i]).toBeLessThan(ratios[i - 1] as number);
    // no wasted level: every step lowers the pixel ratio by at least 5 % (2 -> 1.7 -> ... -> 1)
    for (let i = 1; i < ratios.length; i++) expect((ratios[i] as number) / (ratios[i - 1] as number)).toBeLessThan(0.96);
    // budgets at or above the scene size would change nothing
    expect(levels.filter((l) => l.budget !== null).map((l) => l.budget)).toEqual([350_000]);
  });

  it("adapts only the pixel ratio with a fixed budget or on the desktop, only the budget with a fixed dpr", () => {
    const touch = { touch: true, devicePixelRatio: 3 };
    const fixed = qualityLevels(renderSettings({ render: "auto", budget: 200_000, dpr: null }, touch), SPLATS);
    expect(fixed.every((l) => l.budget === 200_000)).toBe(true);
    const desktop = qualityLevels(renderSettings({ render: "auto", budget: null, dpr: null }, { touch: false, devicePixelRatio: 2 }), SPLATS);
    expect(desktop.every((l) => l.budget === null)).toBe(true);
    const dpr = qualityLevels(renderSettings({ render: "auto", budget: null, dpr: 1.5 }, touch), 2_000_000);
    expect(dpr).toEqual([
      { ratio: 1.5, budget: null },
      { ratio: 1.5, budget: 1_000_000 },
      { ratio: 1.5, budget: 600_000 },
      { ratio: 1.5, budget: 350_000 },
    ]);
    expect(qualityLevels(renderSettings({ render: "max", budget: null, dpr: null }, touch), SPLATS)).toEqual([{ ratio: 2, budget: null }]);
  });
});

describe("AdaptiveQuality (KAN-95)", () => {
  it("keeps full quality on a fast device", () => {
    /** Given 50 fps at full quality (Pixel 8 Pro, render=max), When the camera moves for 30 s, Then nothing is reduced. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, device(0.004, 0.004), 30); // 20 ms
    expect(q.level).toBe(0);
    expect(q.changes).toBe(0);
    expect(q.budget).toBeNull();
  });

  it("keeps full quality at 31 fps with single long frames (no reaction to outliers)", () => {
    /** Given 31 fps and a 12 s frame plus a 300 ms hitch every 2 s, When the camera moves for 60 s, Then nothing is reduced. */
    const q = new AdaptiveQuality(phoneLevels());
    const hitch = (i: number): number => (i === 200 ? 12 : i % 62 === 30 ? 0.3 : 0);
    run(q, () => 1 / 31, 60, hitch);
    expect(q.level).toBe(0);
    expect(q.changes).toBe(0);
  });

  it("treats recurring hitches as load, not as outliers", () => {
    /** Given 16 ms frames with a 100 ms hitch every third frame (about 23 fps), When the camera moves for 10 s, Then the level drops. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 0.016, 10, (i) => (i % 3 === 2 ? 0.084 : 0));
    expect(q.level).toBeGreaterThan(0);
  });

  it("does not walk down the ladder on a display capped at 30 Hz", () => {
    /** Given frames at exactly 30 Hz with jitter whatever the level, When the camera moves for 60 s, Then nothing is reduced. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 1 / 30, 60, (i) => (i % 2 === 0 ? 0.0015 : -0.0015));
    expect(q.level).toBe(0);
  });

  it("lowers the quality on a slow device until the target is held", () => {
    /** Given 20 fps at full quality, When the camera moves for 20 s, Then the level drops and the device reaches >= 30 fps. */
    const slow = device(0.006, 0.011); // ratio 2: 50 ms, ratio 1: 17 ms
    const q = new AdaptiveQuality(phoneLevels());
    run(q, slow, 20);
    expect(q.level).toBeGreaterThan(0);
    expect(q.budget).toBeNull(); // the pixel ratio alone is enough here
    expect(fpsAt(q, slow)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
  });

  it("uses the splat budget when the pixel ratio is not enough", () => {
    /** Given 22 fps even at pixel ratio 1 with all splats, When the camera moves, Then the budget applies and the target is held. */
    const heavy = device(0.008, 0.037); // ratio 1, all splats: 45 ms; 350 k: 32 ms
    const q = new AdaptiveQuality(phoneLevels());
    run(q, heavy, 30);
    expect(q.budget).toBe(350_000);
    expect(fpsAt(q, heavy)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
  });

  it("drops several levels at once when far too slow", () => {
    /** Given 3 fps (software rendering), When the camera moves for 5 s, Then the lowest level is reached. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 0.33, 5);
    expect(q.level).toBe(q.levels.length - 1);
  });

  it("reacts to a lasting dip below the minimum, not to a single slow window", () => {
    /** Given 40 fps with one second at 15 fps, When it passes, Then nothing changes; When 15 fps lasts, Then the level drops. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 1 / 40, 5);
    run(q, () => 1 / 15, 1.05);
    run(q, () => 1 / 40, 5);
    expect(q.level).toBe(0);
    run(q, () => 1 / 15, 4);
    expect(q.level).toBeGreaterThan(0);
  });

  it("raises the quality again with hysteresis when the load goes away", () => {
    /** Given a lowered level, When the device gets fast, Then the quality rises step by step back to full. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 1 / 20, 5);
    expect(q.level).toBeGreaterThan(0);
    run(q, () => 1 / 60, 60);
    expect(q.level).toBe(0);
  });

  it("does not oscillate under constant load", () => {
    /** Given constant load, When the camera moves for 60 s after settling, Then the level does not change any more. */
    for (const perPixelSplat of [0.006, 0.009, 0.011, 0.02, 0.03, 0.037, 0.05]) {
      const q = new AdaptiveQuality(phoneLevels());
      const load = device(0.005, perPixelSplat);
      run(q, load, 30);
      const settled = q.changes;
      const later = run(q, load, 60);
      expect(q.changes - settled, `perPixelSplat ${perPixelSplat}`).toBe(0);
      expect(new Set(later).size).toBe(1);
    }
  });

  it("locks a level that fails right after a raise (no pendulum between budget levels)", () => {
    /** Given a device at 46 fps with LoD that drops below 30 without it, When 120 s pass, Then it tries full quality rarely, not every few seconds. */
    const levels: QualityLevel[] = [
      { ratio: 1, budget: null },
      { ratio: 1, budget: 350_000 },
    ];
    const d: Device = ({ budget }) => (budget === null ? 1 / 26 : 1 / 46);
    const q = new AdaptiveQuality(levels);
    run(q, d, 120);
    // without the lock: one try every ~8 s (15 tries); with 30 s, 60 s, ... at most 3
    expect(q.changes).toBeLessThanOrEqual(1 + 2 * 3);
    expect(q.level).toBe(1);
  });

  it("keeps the pendulum lock when the camera pauses between tries", () => {
    /** Given the same device moving 6 s and standing 3 s in turn, When 300 s pass, Then full quality is tried rarely. */
    const levels: QualityLevel[] = [
      { ratio: 1, budget: null },
      { ratio: 1, budget: 350_000 },
    ];
    const d: Device = ({ budget }) => (budget === null ? 1 / 26 : 1 / 46);
    const q = new AdaptiveQuality(levels);
    for (let i = 0; i < 300 / 9; i++) {
      run(q, d, 6);
      run(q, d, 3, () => 0, false);
    }
    // locks of 30, 60, 120 s: at most 4 tries (2 changes each) plus the first drop
    expect(q.changes).toBeLessThanOrEqual(1 + 2 * 4);
  });

  it("shows the full pixel ratio while still and measures afresh after moving again", () => {
    /** Given a lowered level, When the camera stands still for 0.5 s, Then the full ratio and the same budget; When it moves, Then the learned level. */
    const q = new AdaptiveQuality(phoneLevels());
    run(q, () => 1 / 20, 5);
    const level = q.level;
    const lowered = q.ratio;
    expect(lowered).toBeLessThan(2);
    run(q, () => 0.1, 0.3, () => 0, false);
    expect(q.ratio).toBe(lowered); // not yet still long enough
    run(q, () => 0.1, 0.3, () => 0, false);
    expect(q.ratio).toBe(2);
    q.update(0.02, true);
    expect(q.ratio).toBe(lowered);
    expect(q.level).toBe(level);
  });

  it("still adapts when movement pauses briefly", () => {
    /** Given slow walking with a still frame every 5 frames (resting finger), When 15 s pass, Then the level drops all the same. */
    const q = new AdaptiveQuality(phoneLevels());
    for (let t = 0, i = 0; t < 15; i++) {
      q.update(0.05, i % 5 !== 0);
      t += 0.05;
    }
    expect(q.level).toBeGreaterThan(0);
  });

  it("scales the thresholds with &target=", () => {
    expect(optionsForTarget(null)).toBe(DEFAULT_ADAPTIVE);
    const o = optionsForTarget(60);
    expect([o.targetFps, o.minFps, o.raiseFps]).toEqual([60, 48, 90]);
    const q = new AdaptiveQuality(phoneLevels(), optionsForTarget(1));
    run(q, () => 0.33, 20); // 3 fps meets a target of 1 fps
    expect(q.level).toBe(0);
  });

  it("rejects options without hysteresis", () => {
    expect(() => new AdaptiveQuality(phoneLevels(), { ...DEFAULT_ADAPTIVE, raiseFps: 40 })).toThrow(/hysteresis/);
  });
});

describe("robustWindow (KAN-95)", () => {
  it("leaves out frames far above the median", () => {
    const w = robustWindow([0.02, 0.02, 12, 0.02, 0.02], 4, 1);
    expect(w.frames).toBe(4);
    expect(w.seconds).toBeCloseTo(0.08);
    // at most maxOutliers: a second long frame counts
    expect(robustWindow([0.02, 0.02, 12, 0.02, 0.5], 4, 1).seconds).toBeCloseTo(0.56);
    // slow throughout: nothing is an outlier
    expect(robustWindow([1, 1.2, 0.9], 4, 1).frames).toBe(3);
  });
});
