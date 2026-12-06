// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { AdaptiveResolution, DEFAULT_ADAPTIVE } from "../src/adaptive";

/** Frame time of a device whose cost grows with the pixel count: base + perPixel x ratio^2 (s). */
function device(base: number, perPixel: number): (ratio: number) => number {
  return (ratio) => base + perPixel * ratio * ratio;
}

/** Runs `seconds` of frames while moving; returns the ratios seen. */
function run(a: AdaptiveResolution, frameTime: (ratio: number) => number, seconds: number, moving = true): number[] {
  const seen: number[] = [];
  for (let t = 0; t < seconds; ) {
    const dt = frameTime(a.ratio);
    seen.push(a.update(dt, moving));
    t += dt;
  }
  return seen;
}

describe("AdaptiveResolution (KAN-87)", () => {
  it("lowers the resolution on a slow device until the frame rate is reached", () => {
    /** Given 20 fps at pixel ratio 2, When the camera moves for 15 s, Then the ratio drops and the frame rate reaches >= 33 fps. */
    const slow = device(0.006, 0.011); // ratio 2: 50 ms, ratio 1: 17 ms
    const a = new AdaptiveResolution();
    run(a, slow, 15);
    expect(a.ratio).toBeLessThan(2);
    expect(a.ratio).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.min);
    expect(1 / slow(a.ratio)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.lowFps);
  });

  it("stays at full resolution on a fast device", () => {
    const a = new AdaptiveResolution();
    run(a, device(0.004, 0.002), 10);
    expect(a.ratio).toBe(2);
    expect(a.changes).toBe(0);
  });

  it("does not oscillate under constant load (hysteresis)", () => {
    /** Given constant load, When the camera moves for 60 s, Then the ratio settles and changes at most a few times. */
    for (const perPixel of [0.006, 0.009, 0.011, 0.02, 0.03]) {
      const a = new AdaptiveResolution();
      const load = device(0.005, perPixel);
      run(a, load, 20); // settle
      const settled = a.changes;
      const later = run(a, load, 40);
      expect(a.changes - settled).toBe(0);
      expect(new Set(later).size).toBe(1);
    }
  });

  it("never leaves the range", () => {
    const a = new AdaptiveResolution();
    const seen = run(a, () => 0.2, 30); // 5 fps whatever the resolution
    expect(Math.min(...seen)).toBeGreaterThanOrEqual(DEFAULT_ADAPTIVE.min);
    expect(a.ratio).toBe(DEFAULT_ADAPTIVE.min);
  });

  it("shows full resolution when still and resumes at the learned ratio", () => {
    /** Given a lowered ratio, When the camera stands still for 0.5 s, Then full resolution; When it moves again, Then the learned ratio at once. */
    const a = new AdaptiveResolution();
    const slow = device(0.006, 0.011);
    run(a, slow, 15);
    const learned = a.learnedRatio;
    expect(learned).toBeLessThan(2);
    run(a, () => 0.1, 0.3, false);
    expect(a.ratio).toBe(learned); // not yet still long enough
    run(a, () => 0.1, 0.3, false);
    expect(a.ratio).toBe(DEFAULT_ADAPTIVE.max);
    expect(a.update(0.02, true)).toBe(learned);
  });

  it("still adapts when movement pauses briefly", () => {
    /** Given slow walking with a still frame every 5 frames (resting finger), When 15 s pass, Then the ratio drops all the same. */
    const a = new AdaptiveResolution();
    const slow = device(0.006, 0.011);
    let i = 0;
    for (let t = 0; t < 15; i++) {
      const dt = slow(a.ratio);
      a.update(dt, i % 5 !== 0);
      t += dt;
    }
    expect(a.learnedRatio).toBeLessThan(2);
  });

  it("rejects options without hysteresis", () => {
    expect(() => new AdaptiveResolution({ ...DEFAULT_ADAPTIVE, lowFps: 40, highFps: 45 })).toThrow(/hysteresis/);
  });
});
