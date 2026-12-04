// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FpsMeter } from "../src/stats";

describe("FpsMeter (Q-7 measurement)", () => {
  it("reports the average over the last second and the minimum", () => {
    /** Given 60 fps for 2 s and then 20 fps for 2 s, When measured, Then fps ends at 20 and min is 20. */
    const m = new FpsMeter();
    expect(m.summary()).toBe("fps: – (min –)");
    let t = 0;
    for (; t <= 2000; t += 1000 / 60) m.frame(t);
    expect(m.fps).toBeCloseTo(60, 0);
    for (; t <= 4000; t += 50) m.frame(t);
    expect(m.fps).toBeCloseTo(20, 0);
    expect(m.min).toBeCloseTo(20, 0);
    m.reset();
    expect(m.fps).toBeNull();
  });
});
