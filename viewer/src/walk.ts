// SPDX-License-Identifier: AGPL-3.0-or-later
// Walker state for the "Begehung" mode (KAN-43): position at eye height above the local floor,
// yaw/pitch view, movement with coarse floor collision (slides along blocked axes).

import type { FloorMap } from "./floor";

export interface WalkState {
  readonly x: number;
  readonly y: number;
  readonly z: number;
  /** Rotation around y in radians; 0 looks along -z (three.js camera default). */
  readonly yaw: number;
  /** Rotation around x in radians; positive looks up. */
  readonly pitch: number;
}

export const MAX_PITCH = (85 * Math.PI) / 180;

export function clampPitch(pitch: number): number {
  return Math.max(-MAX_PITCH, Math.min(MAX_PITCH, pitch));
}

/** Turn by (dx, dy) pixels: right/down drag turns right/looks down. */
export function look(state: WalkState, dx: number, dy: number, radiansPerPixel: number): WalkState {
  return {
    ...state,
    yaw: state.yaw - dx * radiansPerPixel,
    pitch: clampPitch(state.pitch - dy * radiansPerPixel),
  };
}

/** Horizontal forward and right unit vectors for a yaw angle. */
export function horizontalAxes(yaw: number): { fx: number; fz: number; rx: number; rz: number } {
  const fx = -Math.sin(yaw);
  const fz = -Math.cos(yaw);
  return { fx, fz, rx: -fz, rz: fx };
}

/**
 * Moves `forward`/`strafe` scene units in the horizontal plane. With a floor map the walker
 * keeps eye height above the local floor and stops at walls and furniture (sliding along them).
 */
export function walk(
  state: WalkState,
  forward: number,
  strafe: number,
  floor: FloorMap | null,
): WalkState {
  const { fx, fz, rx, rz } = horizontalAxes(state.yaw);
  const dx = fx * forward + rx * strafe;
  const dz = fz * forward + rz * strafe;
  if (dx === 0 && dz === 0) return state;
  if (!floor) return { ...state, x: state.x + dx, z: state.z + dz };
  // sub-steps of at most half a cell, so a fast move cannot jump over a thin wall
  const steps = Math.max(1, Math.ceil(Math.hypot(dx, dz) / (floor.cellSize / 2)));
  let current = state;
  for (let i = 0; i < steps; i++) {
    const next = step(current, dx / steps, dz / steps, floor);
    if (next === current) break;
    current = next;
  }
  return current;
}

/** One short step; a blocked step is retried along x and z alone (sliding along walls). */
function step(state: WalkState, dx: number, dz: number, floor: FloorMap): WalkState {
  const candidates: [number, number][] = [
    [state.x + dx, state.z + dz],
    [state.x + dx, state.z],
    [state.x, state.z + dz],
  ];
  for (const [x, z] of candidates) {
    if ((x !== state.x || z !== state.z) && floor.canMove(state.x, state.z, x, z)) {
      return { ...state, x, z, y: floor.eyeYAt(x, z) ?? state.y };
    }
  }
  return state;
}

/** Puts the walker on the floor at (x, z), or at the nearest free spot. */
export function placeWalker(
  x: number,
  z: number,
  yaw: number,
  fallbackY: number,
  floor: FloorMap | null,
): WalkState {
  if (!floor) return { x, y: fallbackY, z, yaw, pitch: 0 };
  const spot = floor.nearestFree(x, z) ?? floor.center;
  return { x: spot.x, z: spot.z, y: floor.eyeYAt(spot.x, spot.z) ?? fallbackY, yaw, pitch: 0 };
}
