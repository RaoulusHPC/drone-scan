// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { GestureTracker, NO_GESTURE } from "../src/gestures";
import { FAST_FACTOR, isMovementKey, keyMove } from "../src/keyboard";

describe("touch gestures (AC 2: swipe = look, two fingers = move)", () => {
  it("turns the view with a one-finger swipe", () => {
    /** Given one finger down, When it swipes right and down, Then the delta is a look delta. */
    const g = new GestureTracker();
    g.down({ id: 1, x: 100, y: 100 });
    expect(g.move({ id: 1, x: 130, y: 110 })).toEqual({ lookX: 30, lookY: 10, forward: 0, strafe: 0 });
  });

  it("moves forward when two fingers drag up", () => {
    const g = new GestureTracker();
    g.down({ id: 1, x: 100, y: 300 });
    g.down({ id: 2, x: 200, y: 300 });
    const d = g.move({ id: 1, x: 100, y: 260 });
    expect(d.lookX).toBe(0);
    expect(d.forward).toBeGreaterThan(0);
  });

  it("moves forward when two fingers spread and sideways when they drag sideways", () => {
    const g = new GestureTracker();
    g.down({ id: 1, x: 100, y: 300 });
    g.down({ id: 2, x: 200, y: 300 });
    expect(g.move({ id: 2, x: 260, y: 300 }).forward).toBeCloseTo(60);
    const h = new GestureTracker();
    h.down({ id: 1, x: 100, y: 300 });
    h.down({ id: 2, x: 200, y: 300 });
    h.move({ id: 1, x: 140, y: 300 });
    const d = h.move({ id: 2, x: 240, y: 300 });
    expect(d.strafe).toBeCloseTo(20);
    expect(d.forward).toBeCloseTo(40);
  });

  it("ignores unknown pointers and a third finger", () => {
    const g = new GestureTracker();
    expect(g.move({ id: 9, x: 0, y: 0 })).toEqual(NO_GESTURE);
    g.down({ id: 1, x: 0, y: 0 });
    g.down({ id: 2, x: 10, y: 0 });
    g.down({ id: 3, x: 20, y: 0 });
    expect(g.move({ id: 3, x: 50, y: 50 })).toEqual(NO_GESTURE);
    g.up(3);
    g.up(2);
    expect(g.activePointers).toBe(1);
    expect(g.move({ id: 1, x: 5, y: 0 }).lookX).toBe(5);
  });
});

describe("keyboard (AC 2: WASD on the desktop)", () => {
  it("maps WASD and arrows", () => {
    expect(keyMove(new Set(["KeyW"]))).toEqual({ forward: 1, strafe: 0 });
    expect(keyMove(new Set(["ArrowDown"]))).toEqual({ forward: -1, strafe: 0 });
    expect(keyMove(new Set(["KeyA"])).strafe).toBe(-1);
    expect(keyMove(new Set(["KeyD"])).strafe).toBe(1);
    expect(keyMove(new Set())).toEqual({ forward: 0, strafe: 0 });
    expect(isMovementKey("KeyW")).toBe(true);
    expect(isMovementKey("KeyQ")).toBe(false);
  });

  it("normalises diagonals and speeds up with Shift", () => {
    const d = keyMove(new Set(["KeyW", "KeyD"]));
    expect(Math.hypot(d.forward, d.strafe)).toBeCloseTo(1);
    expect(keyMove(new Set(["KeyW", "ShiftLeft"])).forward).toBeCloseTo(FAST_FACTOR);
  });
});
