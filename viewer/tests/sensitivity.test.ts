// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import {
  InputSmoother,
  MOUSE_DRAG_DISTANCE,
  ORBIT_DAMPING,
  TOUCH_DEGREES_PER_WIDTH,
  TOUCH_PITCH_DEGREES_PER_HEIGHT,
  lookInput,
  lookRadiansPerPixel,
  moveUnitsPerPixel,
  orbitDamping,
  orbitRotateSpeed,
} from "../src/sensitivity";

const deg = (rad: number): number => (rad * 180) / Math.PI;
/** Phone screens in CSS pixels: Pixel 7 / Pixel 8 Pro portrait and landscape. */
const SCREENS: [number, number][] = [
  [412, 915],
  [448, 998],
  [915, 412],
  [998, 448],
];

describe("one-finger look direction (KAN-101)", () => {
  const radians = { yaw: 0.01, pitch: 0.02 };

  it("turns right when one finger swipes left on touch (the image follows the finger)", () => {
    /** Given the walk mode on a phone, When one finger swipes left, Then the view turns right (positive yaw input). */
    const input = lookInput(-10, 0, true, radians);
    expect(input.yaw).toBeCloseTo(0.1, 12);
    expect(input.pitch).toBeCloseTo(0, 12);
  });

  it("looks down when one finger swipes up on touch", () => {
    /** Given the walk mode on a phone, When one finger swipes up, Then the view tilts down (positive pitch input). */
    const input = lookInput(0, -10, true, radians);
    expect(input.pitch).toBeCloseTo(0.2, 12);
    expect(input.yaw).toBeCloseTo(0, 12);
  });

  it("keeps the touch sensitivity of KAN-86 (only the sign changes)", () => {
    /** Given a swipe over the full screen width, When it is mapped, Then it turns by TOUCH_DEGREES_PER_WIDTH. */
    for (const [w, h] of SCREENS) {
      const r = lookRadiansPerPixel(true, 65, w, h);
      expect(deg(lookInput(-w, 0, true, r).yaw)).toBeCloseTo(TOUCH_DEGREES_PER_WIDTH, 9);
      expect(deg(lookInput(0, -h, true, r).pitch)).toBeCloseTo(TOUCH_PITCH_DEGREES_PER_HEIGHT, 9);
    }
  });

  it("keeps the mouse direction: dragging right turns right, dragging down looks down", () => {
    /** Given a mouse in the walk mode, When it drags right and down, Then the view turns right and looks down (KAN-43). */
    const input = lookInput(10, 10, false, radians);
    expect(input.yaw).toBeCloseTo(0.1, 12);
    expect(input.pitch).toBeCloseTo(0.2, 12);
  });
});

describe("touch sensitivity (AC 2)", () => {
  it("turns the orbit 90-120 degrees per screen width", () => {
    /** Given a phone in portrait or landscape, When one finger swipes over the width, Then the orbit turns 90-120 degrees. */
    for (const [w, h] of SCREENS) {
      // OrbitControls: angle = 2 pi x rotateSpeed x dx / clientHeight
      const angle = deg((2 * Math.PI * orbitRotateSpeed(w, h) * w) / h);
      expect(angle).toBeGreaterThanOrEqual(90);
      expect(angle).toBeLessThanOrEqual(120);
    }
  });

  it("turns the walk view 90-120 degrees per screen width", () => {
    for (const [w, h] of SCREENS) {
      const angle = deg(lookRadiansPerPixel(true, 65, w, h).yaw * w);
      expect(angle).toBeGreaterThanOrEqual(90);
      expect(angle).toBeLessThanOrEqual(120);
    }
  });

  it("tilts the walk view at most 90 degrees per screen height", () => {
    /** Given a phone, When one finger swipes over the height, Then the pitch changes by at most 90 degrees (no tipping on slanted swipes). */
    for (const [w, h] of SCREENS) {
      expect(deg(lookRadiansPerPixel(true, 65, w, h).pitch * h)).toBeLessThanOrEqual(90 + 1e-9);
    }
  });

  it("keeps the desktop mouse unchanged", () => {
    /** Given a mouse, When the sensitivity is computed, Then it is the KAN-43 mapping (fov per screen height). */
    const mouse = (65 * Math.PI) / 180 / 1080;
    expect(lookRadiansPerPixel(false, 65, 1920, 1080)).toEqual({ yaw: mouse, pitch: mouse });
    expect(moveUnitsPerPixel(false, 2.5, 1000)).toBeCloseTo((2.5 * MOUSE_DRAG_DISTANCE) / 1000, 12);
  });

  it("moves slower with two fingers than with the mouse", () => {
    expect(moveUnitsPerPixel(true, 2.5, 900)).toBeLessThan(moveUnitsPerPixel(false, 2.5, 900));
    // a two-finger drag over half the screen height stays below one room height
    expect(moveUnitsPerPixel(true, 1, 900) * 450).toBeLessThan(0.5);
  });
});

describe("InputSmoother (AC 2)", () => {
  const input = { yaw: 1, pitch: -0.5, forward: 2, strafe: -1 };

  it("releases the whole gesture without overshoot", () => {
    /** Given a gesture, When frames pass, Then each component approaches the input monotonically and ends there. */
    const s = new InputSmoother();
    s.add(input);
    const sum = { yaw: 0, pitch: 0, forward: 0, strafe: 0 };
    let last = 0;
    for (let i = 0; i < 120; i++) {
      const out = s.take(1 / 60);
      sum.yaw += out.yaw;
      sum.pitch += out.pitch;
      sum.forward += out.forward;
      sum.strafe += out.strafe;
      expect(sum.forward).toBeGreaterThanOrEqual(last);
      expect(sum.forward).toBeLessThanOrEqual(input.forward + 1e-9);
      last = sum.forward;
    }
    expect(sum.yaw).toBeCloseTo(input.yaw, 5);
    expect(sum.pitch).toBeCloseTo(input.pitch, 5);
    expect(sum.forward).toBeCloseTo(input.forward, 5);
    expect(sum.strafe).toBeCloseTo(input.strafe, 5);
  });

  it("does not depend on the frame rate", () => {
    /** Given 30 fps and 120 fps, When the same time passes, Then the same share is released. */
    const at = (fps: number): number => {
      const s = new InputSmoother();
      s.add(input);
      let forward = 0;
      for (let i = 0; i < fps / 10; i++) forward += s.take(1 / fps).forward; // 0.1 s
      return forward;
    };
    expect(at(30)).toBeCloseTo(at(120), 9);
    expect(at(30)).toBeGreaterThan(0.3 * input.forward); // responsive ...
    expect(at(30)).toBeLessThan(input.forward); // ... but smoothed
  });

  it("is idle after clear", () => {
    const s = new InputSmoother();
    s.add(input);
    expect(s.idle).toBe(false);
    s.clear();
    expect(s.idle).toBe(true);
    expect(s.take(0.016)).toEqual({ yaw: 0, pitch: 0, forward: 0, strafe: 0 });
  });
});

describe("orbit glide", () => {
  /** Share of a swipe's momentum that OrbitControls has applied after `seconds` at `fps`. */
  const glided = (fps: number, seconds: number): number => {
    let rest = 1;
    for (let i = 0; i < fps * seconds; i++) rest *= 1 - orbitDamping(1 / fps);
    return 1 - rest;
  };

  it("keeps the three.js default at 60 fps", () => {
    expect(orbitDamping(1 / 60)).toBeCloseTo(ORBIT_DAMPING, 9);
  });

  it("does not depend on the frame rate", () => {
    /** Given 5, 30 and 120 fps, When the same time passes, Then the glide has come equally far. */
    expect(glided(5, 1)).toBeCloseTo(glided(60, 1), 9);
    expect(glided(30, 1)).toBeCloseTo(glided(120, 1), 9);
    expect(glided(2, 2)).toBeGreaterThan(0.99); // over after about 2 s even at 2 fps
  });

  it("does not glide in a frame without time", () => {
    expect(orbitDamping(0)).toBe(0);
    expect(orbitDamping(-1)).toBe(0);
  });
});
