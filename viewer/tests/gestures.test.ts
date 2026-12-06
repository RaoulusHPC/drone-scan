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

  /** Drags both fingers (100 px apart) by (dx, dy) and returns the summed delta. */
  function twoFingerDrag(dx: number, dy: number): { forward: number; strafe: number; look: number } {
    const g = new GestureTracker();
    g.down({ id: 1, x: 100, y: 300 });
    g.down({ id: 2, x: 200, y: 300 });
    const a = g.move({ id: 1, x: 100 + dx, y: 300 + dy });
    const b = g.move({ id: 2, x: 200 + dx, y: 300 + dy });
    return { forward: a.forward + b.forward, strafe: a.strafe + b.strafe, look: a.lookX + a.lookY + b.lookX + b.lookY };
  }

  it("drags the room with two fingers: the view follows the fingers (KAN-94 AC 1)", () => {
    /**
     * Given two fingers in the walk mode,
     * When they drag left/right/up/down,
     * Then the walker moves the opposite way, so the room follows the fingers (as in the orbit).
     */
    const cases: [number, number, number, number][] = [
      [-40, 0, 0, 40], // left → walk right
      [40, 0, 0, -40], // right → walk left
      [0, 40, 40, 0], // down → walk forward
      [0, -40, -40, 0], // up → walk back
    ];
    for (const [dx, dy, forward, strafe] of cases) {
      const d = twoFingerDrag(dx, dy);
      expect(d.forward).toBeCloseTo(forward);
      expect(d.strafe).toBeCloseTo(strafe);
      expect(d.look).toBe(0);
    }
  });

  it("moves forward when two fingers spread and back when they pinch", () => {
    /** Given two fingers, When they spread (room grows) or pinch, Then the walker moves forward or back. */
    const g = new GestureTracker();
    g.down({ id: 1, x: 100, y: 300 });
    g.down({ id: 2, x: 200, y: 300 });
    expect(g.move({ id: 2, x: 260, y: 300 }).forward).toBeCloseTo(60);
    expect(g.move({ id: 2, x: 220, y: 300 }).forward).toBeCloseTo(-40);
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
