// SPDX-License-Identifier: AGPL-3.0-or-later
// Touch sensitivity of the navigation (KAN-86). On a phone a swipe over the screen width turns
// the view by TOUCH_DEGREES_PER_WIDTH, independent of the aspect ratio; two-finger movement is
// slower than with the mouse and smoothed (short glide). One finger drags the image along in the
// walk mode (KAN-101): swiping left turns right. Mouse and wheel stay as in KAN-43.

/** Swipe over the full screen width = this rotation on touch screens (AC: 90-120 degrees). */
export const TOUCH_DEGREES_PER_WIDTH = 105;
/** Walk mode: a swipe over the full screen height tilts the view by this much (a slanted
 *  sideways swipe must not tip the view; the pitch range is only +-85 degrees). */
export const TOUCH_PITCH_DEGREES_PER_HEIGHT = 90;
/** Two-finger drag over the full screen height moves this many units (room heights). */
export const TOUCH_DRAG_DISTANCE = 0.8;
/** Mouse/wheel movement: a drag over the full screen height moves this many units (KAN-43). */
export const MOUSE_DRAG_DISTANCE = 1.5;
/** Orbit pinch and two-finger pan on touch screens (OrbitControls default 1). */
export const TOUCH_ZOOM_SPEED = 0.8;
export const TOUCH_PAN_SPEED = 0.8;
/** Smoothing time constants in s for look and movement on touch screens. */
export const TOUCH_LOOK_SMOOTHING = 0.05;
export const TOUCH_MOVE_SMOOTHING = 0.15;

/** Orbit glide: OrbitControls' default damping share per frame, meant for this frame rate. */
export const ORBIT_DAMPING = 0.05;
export const ORBIT_DAMPING_FPS = 60;

const degToRad = (deg: number): number => (deg * Math.PI) / 180;

/**
 * OrbitControls `rotateSpeed` for touch: OrbitControls turns 2 pi x rotateSpeed per screen
 * *height*, so a swipe over the width turns 2 pi x rotateSpeed x width / height.
 */
export function orbitRotateSpeed(width: number, height: number): number {
  if (width <= 0 || height <= 0) return 1;
  return (degToRad(TOUCH_DEGREES_PER_WIDTH) * height) / (2 * Math.PI * width);
}

/**
 * OrbitControls `dampingFactor` for a frame of `dt` seconds. OrbitControls releases this share
 * of the remaining momentum per frame, so a fixed factor makes the glide last a fixed number of
 * *frames*: seconds at few fps. Scaled to the frame time it lasts as long as at 60 fps.
 * (OrbitControls also updates on pointer moves with the last factor; that only spreads the
 * same turn differently over the frames.)
 */
export function orbitDamping(dt: number): number {
  return 1 - (1 - ORBIT_DAMPING) ** (Math.max(dt, 0) * ORBIT_DAMPING_FPS);
}

/** Look rotation per CSS pixel in walk mode (yaw, pitch); with the mouse one screen height = vertical fov. */
export function lookRadiansPerPixel(
  touch: boolean,
  fovDegrees: number,
  width: number,
  height: number,
): { yaw: number; pitch: number } {
  if (!touch) {
    const mouse = degToRad(fovDegrees) / Math.max(height, 1);
    return { yaw: mouse, pitch: mouse };
  }
  return {
    yaw: degToRad(TOUCH_DEGREES_PER_WIDTH) / Math.max(width, 1),
    pitch: degToRad(TOUCH_PITCH_DEGREES_PER_HEIGHT) / Math.max(height, 1),
  };
}

/**
 * Look change in radians for a one-finger/mouse drag of (dx, dy) CSS pixels in walk mode
 * (positive yaw = turn right, positive pitch = look down). On touch screens the image follows
 * the finger like the two-finger drag (KAN-101): swiping left turns right, swiping up looks
 * down. The mouse keeps the first-person mapping of KAN-43 (dragging right turns right).
 */
export function lookInput(
  dx: number,
  dy: number,
  touch: boolean,
  radians: { yaw: number; pitch: number },
): { yaw: number; pitch: number } {
  const sign = touch ? -1 : 1;
  return { yaw: sign * dx * radians.yaw, pitch: sign * dy * radians.pitch };
}

/** Walk distance per CSS pixel of a two-finger drag, in scene units. */
export function moveUnitsPerPixel(touch: boolean, unit: number, height: number): number {
  return (unit * (touch ? TOUCH_DRAG_DISTANCE : MOUSE_DRAG_DISTANCE)) / Math.max(height, 1);
}

export interface WalkInput {
  /** Look change in radians (positive yaw = turn right, positive pitch = look down). */
  readonly yaw: number;
  readonly pitch: number;
  /** Movement in scene units. */
  readonly forward: number;
  readonly strafe: number;
}

export const NO_INPUT: WalkInput = { yaw: 0, pitch: 0, forward: 0, strafe: 0 };

/** Below this the rest of a gesture is dropped (no endless micro-movement). */
const EPSILON = 1e-6;

/**
 * Exponential smoothing of gesture input: `add` collects what the fingers did, `take(dt)`
 * releases the share 1 - exp(-dt / tau). The sum over many frames equals the input (no
 * overshoot) and does not depend on the frame rate.
 */
export class InputSmoother {
  private pending = { yaw: 0, pitch: 0, forward: 0, strafe: 0 };

  constructor(
    private readonly lookTau: number = TOUCH_LOOK_SMOOTHING,
    private readonly moveTau: number = TOUCH_MOVE_SMOOTHING,
  ) {}

  add(input: WalkInput): void {
    this.pending.yaw += input.yaw;
    this.pending.pitch += input.pitch;
    this.pending.forward += input.forward;
    this.pending.strafe += input.strafe;
  }

  clear(): void {
    this.pending = { yaw: 0, pitch: 0, forward: 0, strafe: 0 };
  }

  get idle(): boolean {
    const p = this.pending;
    return p.yaw === 0 && p.pitch === 0 && p.forward === 0 && p.strafe === 0;
  }

  take(dt: number): WalkInput {
    const share = (tau: number): number => (tau > 0 ? 1 - Math.exp(-Math.max(dt, 0) / tau) : 1);
    const look = share(this.lookTau);
    const move = share(this.moveTau);
    const p = this.pending;
    const part = (value: number, s: number): number => (Math.abs(value) < EPSILON ? value : value * s);
    const out = {
      yaw: part(p.yaw, look),
      pitch: part(p.pitch, look),
      forward: part(p.forward, move),
      strafe: part(p.strafe, move),
    };
    this.pending = {
      yaw: p.yaw - out.yaw,
      pitch: p.pitch - out.pitch,
      forward: p.forward - out.forward,
      strafe: p.strafe - out.strafe,
    };
    return out;
  }
}
