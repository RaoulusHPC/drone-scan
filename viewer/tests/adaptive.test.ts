// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { AdaptiveQuality, DEFAULT_ADAPTIVE, type QualityAxes, optionsForTarget, robustWindow } from "../src/adaptive";
import { BENCH_WARMUP } from "../src/bench";
import { qualityAxes, renderSettings } from "../src/render";

const touch = { touch: true, devicePixelRatio: 3 };
const auto = { render: "auto", budget: null, dpr: null } as const;
/** Steps of a phone: pixel ratio 2 down to 1, budgets below the scene size. */
const phone = (splats: number): QualityAxes => qualityAxes(renderSettings(auto, touch), splats);

/** Frame time (s) of a device: base + fill x ratio^2 + splat x share of the splats drawn. */
type Device = (q: AdaptiveQuality) => number;
function device(splats: number, base: number, fill: number, splat: number): Device {
  return (q) => base + fill * q.ratio * q.ratio + splat * (q.budget === null ? 1 : Math.min(q.budget, splats) / splats);
}
/** 538 k splats (Pixel 8 Pro scene of KAN-87); 1.5 M: a larger scene with all three budgets. */
const S = 538_000;
const BIG = 1_500_000;

/** Runs `seconds` of frames; `extra(i)` adds time to frame i (hitches). Returns the levels seen. */
function run(q: AdaptiveQuality, d: Device, seconds: number, extra: (i: number) => number = () => 0, moving = true): number[] {
  const seen: number[] = [];
  for (let t = 0, i = 0; t < seconds; i++) {
    const dt = d(q) + extra(i);
    q.update(dt, moving);
    seen.push(q.level);
    t += dt;
  }
  return seen;
}

describe("qualityAxes (KAN-95)", () => {
  it("starts with full quality and steps the pixel ratio and the budgets below the scene size", () => {
    /** Given a phone, When the steps are built, Then ratio 2 down to 1 (at least 5 % per step) and all splats down to the budgets below the scene size. */
    const { ratios, budgets } = phone(S);
    expect(ratios[0]).toBe(2);
    expect(ratios.at(-1)).toBe(1);
    for (let i = 1; i < ratios.length; i++) expect((ratios[i] as number) / (ratios[i - 1] as number)).toBeLessThan(0.96);
    expect(budgets).toEqual([null, 350_000, 200_000]);
    expect(phone(BIG).budgets).toEqual([null, 1_000_000, 600_000, 350_000, 200_000]);
    expect(phone(100_000).budgets).toEqual([null, 200_000]); // small scene: LoD drops tiny splats only
  });

  it("adapts only the pixel ratio with a fixed budget or on the desktop, only the budget with a fixed dpr", () => {
    expect(qualityAxes(renderSettings({ ...auto, budget: 200_000 }, touch), S).budgets).toEqual([200_000]);
    expect(qualityAxes(renderSettings(auto, { touch: false, devicePixelRatio: 2 }), S).budgets).toEqual([null]);
    expect(qualityAxes(renderSettings({ ...auto, dpr: 1.5 }, touch), BIG)).toEqual({
      ratios: [1.5],
      budgets: [null, 1_000_000, 600_000, 350_000, 200_000],
    });
    expect(qualityAxes(renderSettings({ ...auto, render: "max" }, touch), S)).toEqual({ ratios: [2], budgets: [null] });
  });
});

describe("AdaptiveQuality (KAN-95)", () => {
  it("keeps full quality on a fast device", () => {
    /** Given 50 fps at full quality (Pixel 8 Pro on 06.12., render=max), When the camera moves for 30 s, Then nothing is reduced. */
    const q = new AdaptiveQuality(phone(S));
    run(q, () => 0.02, 30);
    expect(q.level).toBe(0);
    expect(q.changes).toBe(0);
    expect(q.budget).toBeNull();
  });

  it("keeps full quality at 32 fps with rare long frames (no reaction to outliers)", () => {
    /** Given 32 fps with a 12 s frame (KAN-97) and later a 300 ms hitch every 8 s, When the camera moves for 90 s, Then nothing is reduced. */
    const q = new AdaptiveQuality(phone(S));
    run(q, () => 1 / 32, 90, (i) => (i === 200 ? 12 : i % 256 === 128 ? 0.3 : 0));
    expect(q.changes).toBe(0);
  });

  it("counts a hitch every 2 s as load (KAN-95: the 1 s minimum would miss 24 fps)", () => {
    /** Given 31 fps with a 300 ms hitch every 2 s (about 27 fps, a 1 s window at about 22), pixel bound, When the camera moves for 20 s, Then the quality drops. */
    const q = new AdaptiveQuality(phone(S));
    run(q, (a) => (1 / 31) * (a.ratio / 2) ** 2, 20, (i) => (i % 62 === 30 ? 0.3 * (q.ratio / 2) ** 2 : 0));
    expect(q.level).toBeGreaterThan(0);
  });

  it("treats recurring hitches as load, not as outliers", () => {
    /** Given 16 ms frames with a 100 ms hitch every third frame at ratio 2 (about 23 fps, pixel bound), When the camera moves for 10 s, Then the quality drops. */
    const q = new AdaptiveQuality(phone(S));
    run(q, (a) => 0.004 * a.ratio * a.ratio, 10, (i) => (i % 3 === 2 ? 0.021 * q.ratio * q.ratio : 0));
    expect(q.level).toBeGreaterThan(0);
  });

  it("counts recurring sort hitches as load and lowers the budget (PO test 08.12.)", () => {
    /** Given 33 ms frames plus a 200 ms hitch every 0.45 s whose cost grows with the splats (406 k splats, about 21 fps like the Pixel 8 Pro on 08.12.), When BENCH_WARMUP seconds pass, Then the budget is lowered and the measured frame rate including the hitches is >= 30. */
    const splats = 406_000;
    const q = new AdaptiveQuality(phone(splats));
    const share = (): number => (q.budget === null ? 1 : q.budget / splats);
    let sinceHitch = 0;
    const frame = (): number => {
      let dt = 0.012 + 0.002 * q.ratio ** 2 + 0.012 * share();
      sinceHitch += dt;
      if (sinceHitch >= 0.45) {
        dt += 0.19 * share();
        sinceHitch = 0;
      }
      return dt;
    };
    expect(1 / (0.012 + 0.008 + 0.012 + 0.19 / 14)).toBeLessThan(23); // about 21 fps at full quality
    run(q, frame, BENCH_WARMUP);
    expect(q.budget).not.toBeNull();
    const settled = q.changes;
    let frames = 0;
    let seconds = 0;
    for (; seconds < 20; frames++) {
      const dt = frame();
      q.update(dt, true);
      seconds += dt;
    }
    expect(frames / seconds).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
    expect(q.changes - settled).toBe(0); // settled: no pendulum during the measured flight
  });

  it("keeps full quality on a display capped at 30 Hz", () => {
    /** Given frames at 30 Hz with jitter whatever the quality, When the camera moves for 60 s, Then full quality at the end, a try per axis and at most one more after 30 s. */
    const q = new AdaptiveQuality(phone(S));
    run(q, () => 1 / 30, 60, (i) => (i % 2 === 0 ? 0.0015 : -0.0015 + (i % 7 === 0 ? 0.002 : 0)));
    expect(q.level).toBe(0);
    expect(q.changes).toBeLessThanOrEqual(3 + 3); // both axes tried, once more after 30 s
  });

  it("lowers the pixel ratio on a pixel-bound device and keeps all splats", () => {
    /** Given 20 fps at ratio 2, cost mostly per pixel, When the camera moves for 20 s, Then the ratio drops, all splats stay and >= 30 fps. */
    const d = device(S, 0.006, 0.011, 0.002);
    const q = new AdaptiveQuality(phone(S));
    run(q, d, 20);
    expect(q.ratio).toBeLessThan(2);
    expect(q.budget).toBeNull();
    expect(1 / d(q)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
  });

  it("lowers the budget on a splat-bound device and keeps the full pixel ratio (PO test 07.12.)", () => {
    /** Given about 19 fps that hardly changes with the pixel ratio (a larger scene), When the camera moves for 20 s, Then the ratio step is taken back, the budget drops and >= 30 fps. */
    const d = device(BIG, 0.01, 0.002, 0.035);
    const q = new AdaptiveQuality(phone(BIG));
    run(q, d, 20);
    expect(q.bottleneck).toEqual({ ratio: false, budget: true });
    expect(q.ratio).toBe(2);
    expect(q.budget).not.toBeNull();
    expect(1 / d(q)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
  });

  it("settles within the warm-up of the measurement flight", () => {
    /** Given a splat-bound, a pixel-bound and a mixed device at 17-20 fps (PO test 07.12.: about 20 fps), When BENCH_WARMUP seconds pass, Then the target is held already; a mixed device at 14 fps 4 s later. */
    const devices: [string, Device, QualityAxes, number][] = [
      ["splat-bound", device(BIG, 0.01, 0.002, 0.035), phone(BIG), BENCH_WARMUP],
      ["pixel-bound", device(S, 0.006, 0.011, 0.002), phone(S), BENCH_WARMUP],
      ["mixed", device(BIG, 0.008, 0.006, 0.025), phone(BIG), BENCH_WARMUP],
      ["mixed, 14 fps", device(BIG, 0.008, 0.008, 0.03), phone(BIG), BENCH_WARMUP + 4],
    ];
    for (const [name, d, axes, seconds] of devices) {
      const q = new AdaptiveQuality(axes);
      expect(1 / d(q), name).toBeLessThan(21);
      run(q, d, seconds);
      expect(1 / d(q), name).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
    }
  });

  it("stays at full quality when neither axis helps", () => {
    /** Given 3 fps whatever the quality (e.g. a stalled renderer), When the camera moves for 60 s, Then the tried steps are taken back and tried again only after 30 s. */
    const q = new AdaptiveQuality(phone(S));
    run(q, () => 0.33, 60);
    expect(q.level).toBe(0);
    expect(q.changes).toBeLessThanOrEqual(3 + 3); // both axes tried, once more after 30 s
  });

  it("finds the helping axis when the load rises after a long good phase (warm device)", () => {
    /** Given 60 s at 38 fps, then the device gets twice as slow (pixel bound), When the camera moves on, Then the pixel ratio drops and >= 30 fps. */
    const fast = device(S, 0.003, 0.0055, 0.001);
    const slow = device(S, 0.006, 0.011, 0.002);
    const q = new AdaptiveQuality(phone(S));
    run(q, fast, 60);
    expect(q.level).toBe(0);
    run(q, slow, 20);
    expect(q.bottleneck.ratio).toBe(true);
    expect(q.ratio).toBeLessThan(2);
    expect(1 / slow(q)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.targetFps);
  });

  it("tries an axis again once the frame rate has changed (verdict expires)", () => {
    /** Given a splat-bound device (pixel ratio judged useless), When it becomes pixel bound and slow, Then the pixel ratio is lowered after all. */
    const q = new AdaptiveQuality(phone(BIG));
    const splatBound = device(BIG, 0.01, 0.002, 0.035);
    run(q, splatBound, 20);
    expect(q.bottleneck.ratio).toBe(false);
    const pixelBound = (a: AdaptiveQuality): number => splatBound(a) + 0.03 * a.ratio * a.ratio;
    run(q, pixelBound, 30);
    expect(q.ratio).toBeLessThan(2);
  });

  it("does not retry a useless axis again and again when the view changes the load", () => {
    /** Given a splat-bound device that misses the target even at the lowest budget, with the load swinging +-30 % with the view (period 8 s), When the camera moves for 120 s, Then the number of changes stays small. */
    let t = 0;
    const base = device(BIG, 0.02, 0.002, 0.06);
    const d: Device = (a) => {
      const dt = base(a) * (1 + 0.3 * Math.sin((2 * Math.PI * t) / 8));
      t += dt;
      return dt;
    };
    const q = new AdaptiveQuality(phone(BIG));
    run(q, d, 120);
    // way down the budget and a try of the pixel ratio (about 6 changes), then retries only after
    // 30 s and 60 s more (2 changes each); without the expiry times a retry every few seconds
    expect(q.changes).toBeLessThanOrEqual(14);
  });

  it("judges the gain robustly under view-dependent jitter", () => {
    /** Given a splat-bound device whose frame time drifts by +-10 % with the view plus frame noise (seeded), When the camera moves for 30 s, 20 times, Then the target is held in every run and at most one pixel ratio step is lost in almost all. */
    let held = 0;
    let sharp = 0;
    for (let seed = 1; seed <= 20; seed++) {
      let x = seed;
      const random = (): number => ((x = (x * 1664525 + 1013904223) >>> 0) / 2 ** 32);
      const base = device(BIG, 0.01, 0.002, 0.035);
      // slow drift with the view (period about 4 s) plus frame noise
      let t = 0;
      const d: Device = (a) => {
        const dt = base(a) * (1 + 0.1 * Math.sin(t / 0.6 + seed) + 0.05 * (random() - 0.5));
        t += dt;
        return dt;
      };
      const q = new AdaptiveQuality(phone(BIG));
      run(q, d, 30);
      if (1 / base(q) >= DEFAULT_ADAPTIVE.targetFps) held++;
      if (q.ratio >= 1.7) sharp++;
    }
    expect(held).toBe(20);
    expect(sharp).toBeGreaterThanOrEqual(18);
  });

  it("goes back along the raised axis when a raise fails, not into a locked state", () => {
    /** Given a device at 46 fps with the budget and 26 fps without, whose pixel ratio does not help, When a raise to all splats fails, Then the budget is taken again (no pixel ratio step). */
    const axes: QualityAxes = { ratios: [2, 1.7], budgets: [null, 350_000] };
    const d: Device = (q) => (q.budget === null ? 1 / 26 : 1 / 46);
    const q = new AdaptiveQuality(axes);
    let ratioChanges = 0;
    let last = q.ratio;
    for (let t = 0; t < 120; ) {
      const dt = d(q);
      q.update(dt, true);
      if (q.ratio !== last) ratioChanges++;
      last = q.ratio;
      t += dt;
    }
    expect(q.budget).toBe(350_000);
    // the pixel ratio was tried once at the start (down and back), never after a failed raise
    expect(ratioChanges).toBe(2);
    expect(q.changes).toBeLessThanOrEqual(2 + 1 + 2 * 3);
  });

  it("takes several steps at once on an axis that has helped", () => {
    /** Given about 8 fps, pixel bound, When the camera moves for 6 s, Then the lowest ratio is reached in fewer changes than steps. */
    const d = device(S, 0.003, 0.03, 0.001);
    const q = new AdaptiveQuality(phone(S));
    run(q, d, 6);
    expect(q.ratio).toBe(1);
    expect(q.changes).toBeLessThan(phone(S).ratios.length - 1);
  });

  it("reacts to a lasting dip below the minimum, not to a single slow window", () => {
    /** Given 40 fps with half a second at 15 fps, When it passes, Then nothing changes; When 15 fps lasts, Then the quality drops. */
    const q = new AdaptiveQuality(phone(S));
    const at = (fps: number): Device => (a) => (1 / fps) * (a.ratio / 2) ** 2;
    run(q, at(40), 5);
    run(q, at(15), 0.55);
    run(q, at(40), 5);
    expect(q.level).toBe(0);
    run(q, at(15), 4);
    expect(q.level).toBeGreaterThan(0);
  });

  it("raises the quality again with hysteresis when the load goes away", () => {
    /** Given a lowered quality, When the device gets fast, Then it rises step by step back to full. */
    const q = new AdaptiveQuality(phone(S));
    run(q, device(S, 0.006, 0.011, 0.002), 10);
    expect(q.level).toBeGreaterThan(0);
    run(q, () => 1 / 60, 60);
    expect(q.level).toBe(0);
  });

  it("does not oscillate under constant load", () => {
    /** Given constant load (pixel-, splat-bound), When the camera moves for 60 s after settling, Then the quality stays, apart from at most one try of a useless axis (down and back). */
    const cases: [Device, QualityAxes][] = [];
    for (const fill of [0.006, 0.009, 0.011, 0.02, 0.03]) cases.push([device(S, 0.005, fill, 0.002), phone(S)]);
    for (const splat of [0.02, 0.035, 0.05, 0.08]) cases.push([device(BIG, 0.005, 0.002, splat), phone(BIG)]);
    for (const [d, axes] of cases) {
      const q = new AdaptiveQuality(axes);
      run(q, d, 30);
      const settled = q.changes;
      const level = q.level;
      run(q, d, 60);
      expect(q.changes - settled).toBeLessThanOrEqual(2);
      expect(q.level).toBe(level);
    }
  });

  it("locks a state that fails right after a raise (no pendulum between LoD on and off)", () => {
    /** Given 46 fps with LoD and 26 fps without, When 120 s pass, Then full quality is tried rarely, not every few seconds. */
    const axes: QualityAxes = { ratios: [1], budgets: [null, 350_000] };
    const d: Device = (q) => (q.budget === null ? 1 / 26 : 1 / 46);
    const q = new AdaptiveQuality(axes);
    run(q, d, 120);
    // locks of 30 s and 60 s: at most 3 tries (2 changes each) plus the first drop
    expect(q.changes).toBeLessThanOrEqual(1 + 2 * 3);
    expect(q.budget).toBe(350_000);
  });

  it("keeps the pendulum lock when the camera pauses between tries", () => {
    /** Given the same device moving 6 s and standing 3 s in turn, When 300 s pass, Then full quality is tried rarely. */
    const axes: QualityAxes = { ratios: [1], budgets: [null, 350_000] };
    const d: Device = (q) => (q.budget === null ? 1 / 26 : 1 / 46);
    const q = new AdaptiveQuality(axes);
    for (let i = 0; i < 300 / 9; i++) {
      run(q, d, 6);
      run(q, d, 3, () => 0, false);
    }
    // locks of 30, 60, 120 s: at most 4 tries (2 changes each) plus the first drop
    expect(q.changes).toBeLessThanOrEqual(1 + 2 * 4);
  });

  it("shows the full pixel ratio while still and keeps the learned state", () => {
    /** Given a lowered ratio, When the camera stands still for 0.5 s, Then the full ratio; When it moves, Then the learned ratio at once. */
    const q = new AdaptiveQuality(phone(S));
    run(q, device(S, 0.006, 0.011, 0.002), 10);
    const lowered = q.ratio;
    expect(lowered).toBeLessThan(2);
    run(q, () => 0.1, 0.3, () => 0, false);
    expect(q.ratio).toBe(lowered); // not yet still long enough
    run(q, () => 0.1, 0.3, () => 0, false);
    expect(q.ratio).toBe(2);
    q.update(0.02, true);
    expect(q.ratio).toBe(lowered);
  });

  it("still adapts when movement pauses briefly", () => {
    /** Given slow walking with a still frame every 5 frames (resting finger), When 15 s pass, Then the quality drops all the same. */
    const q = new AdaptiveQuality(phone(S));
    const d = device(S, 0.006, 0.011, 0.002);
    for (let t = 0, i = 0; t < 15; i++) {
      const dt = d(q);
      q.update(dt, i % 5 !== 0);
      t += dt;
    }
    expect(q.level).toBeGreaterThan(0);
  });

  it("scales the thresholds with &target=", () => {
    expect(optionsForTarget(null)).toBe(DEFAULT_ADAPTIVE);
    const o = optionsForTarget(60);
    expect([o.targetFps, o.minFps, o.raiseFps]).toEqual([60, 48, 90]);
    const q = new AdaptiveQuality(phone(S), optionsForTarget(1));
    run(q, () => 0.33, 20); // 3 fps meets a target of 1 fps
    expect(q.changes).toBe(0);
  });

  it("rejects options without hysteresis", () => {
    expect(() => new AdaptiveQuality(phone(S), { ...DEFAULT_ADAPTIVE, raiseFps: 40 })).toThrow(/hysteresis/);
  });
});

describe("robustWindow (KAN-95)", () => {
  it("leaves out the longest frame if far above the median", () => {
    const w = robustWindow([0.02, 0.02, 12, 0.02, 0.02], 4, 1);
    expect(w.frames).toBe(4);
    expect(w.seconds).toBeCloseTo(0.08);
    // at most maxOutliers: a second long frame counts
    expect(robustWindow([0.02, 0.02, 12, 0.02, 0.5], 4, 1).seconds).toBeCloseTo(0.56);
    // slow throughout: nothing is an outlier
    expect(robustWindow([1, 1.2, 0.9], 4, 1).frames).toBe(3);
  });
});
