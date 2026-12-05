// SPDX-License-Identifier: AGPL-3.0-or-later
// Scene frame and start view (KAN-86): characteristic size, room footprint and a start pose
// inside the room at eye height. Real scenes carry floaters far outside the room, so the
// footprint uses percentiles of the splat centres, never min/max. Pure logic (no three.js).

import { type FloorMap, quantileSorted } from "./floor";

export interface Vec3 {
  readonly x: number;
  readonly y: number;
  readonly z: number;
}

/** Horizontal extent of the room (percentile box of the splat centres). */
export interface Footprint {
  readonly minX: number;
  readonly maxX: number;
  readonly minZ: number;
  readonly maxZ: number;
}

export interface StartPose {
  readonly position: Vec3;
  /** Orbit target: the room centre at the camera's height (the view starts level). */
  readonly target: Vec3;
  /** View direction around y in radians, as in walk.ts (0 looks along -z). */
  readonly yaw: number;
}

export interface SceneFrame {
  /** Characteristic size (room height, or percentile box height without a floor map). */
  readonly unit: number;
  /** Room centre at eye height (with a floor map) or centre of the percentile box. */
  readonly center: Vec3;
  readonly footprint: Footprint;
  readonly floor: FloorMap | null;
  readonly start: StartPose;
}

export interface FrameOptions {
  /** Percentile box [q, 1 - q] of the splat centres (drops floaters). */
  readonly percentile: number;
  /** Start camera distance from the centre along the longer room axis: this share of the
   *  half extent (stays inside the walls) ... */
  readonly startShare: number;
  /** ... but at most this many units (a long hall would otherwise start far away) ... */
  readonly startMaxUnits: number;
  /** ... and at least this many units (the orbit needs a distance to its target). */
  readonly startMinUnits: number;
  /** Tries when moving the start camera towards the centre to leave an obstacle cell. */
  readonly startSteps: number;
}

export const DEFAULT_FRAME_OPTIONS: FrameOptions = {
  percentile: 0.05,
  startShare: 0.7,
  startMaxUnits: 1.2,
  startMinUnits: 0.1,
  startSteps: 8,
};

function sortedAxis(positions: Float32Array, axis: number, keep: (i: number) => boolean): Float32Array {
  const values: number[] = [];
  for (let i = 0; i < positions.length / 3; i++) if (keep(i)) values.push(positions[3 * i + axis] as number);
  return Float32Array.from(values).sort();
}

/** Yaw that looks from `from` towards `to` (horizontal). */
export function yawTowards(from: Vec3, to: Vec3): number {
  return Math.atan2(-(to.x - from.x), -(to.z - from.z));
}

/**
 * Frame of a scene from interleaved splat centres (x, y, z, ...) and the optional floor map.
 * With a floor map only splats between floor and ceiling count for the footprint.
 */
export function computeFrame(
  positions: Float32Array,
  floor: FloorMap | null,
  options: FrameOptions = DEFAULT_FRAME_OPTIONS,
): SceneFrame {
  const count = Math.floor(positions.length / 3);
  if (count === 0) throw new Error("scene without splats");
  const q = options.percentile;
  const inRoom = floor
    ? (i: number): boolean => {
        const y = positions[3 * i + 1] as number;
        return y >= floor.floorY && y <= floor.ceilingY;
      }
    : (): boolean => true;
  let xs = sortedAxis(positions, 0, inRoom);
  let zs = sortedAxis(positions, 2, inRoom);
  if (xs.length === 0) {
    xs = sortedAxis(positions, 0, () => true);
    zs = sortedAxis(positions, 2, () => true);
  }
  const footprint: Footprint = {
    minX: quantileSorted(xs, q),
    maxX: quantileSorted(xs, 1 - q),
    minZ: quantileSorted(zs, q),
    maxZ: quantileSorted(zs, 1 - q),
  };
  const cx = (footprint.minX + footprint.maxX) / 2;
  const cz = (footprint.minZ + footprint.maxZ) / 2;
  let unit: number;
  let cy: number;
  if (floor) {
    unit = floor.roomHeight;
    cy = floor.floorY + floor.eyeHeight;
  } else {
    const ys = sortedAxis(positions, 1, () => true);
    const y0 = quantileSorted(ys, q);
    const y1 = quantileSorted(ys, 1 - q);
    unit = Math.max(y1 - y0, 1e-3);
    cy = (y0 + y1) / 2;
  }
  const center = { x: cx, y: cy, z: cz };
  return { unit, center, footprint, floor, start: startPose(center, footprint, unit, floor, options) };
}

/**
 * Start camera inside the room: on the longer horizontal axis in front of the centre, looking
 * across it, at eye height. With a floor map it moves towards the centre (then tries the other
 * side) until it stands on free floor (not in a wall or furniture, not in an empty margin
 * outside the room); if none is free, at the free spot nearest to the centre.
 */
export function startPose(
  center: Vec3,
  footprint: Footprint,
  unit: number,
  floor: FloorMap | null,
  options: FrameOptions = DEFAULT_FRAME_OPTIONS,
): StartPose {
  const width = footprint.maxX - footprint.minX;
  const depth = footprint.maxZ - footprint.minZ;
  const alongX = width > depth;
  const half = (alongX ? width : depth) / 2;
  const far = Math.min(options.startShare * half, options.startMaxUnits * unit);
  const near = Math.min(options.startMinUnits * unit, far);
  const at = (d: number): { x: number; z: number } =>
    alongX ? { x: center.x + d, z: center.z } : { x: center.x, z: center.z + d };
  let spot = at(far);
  if (floor) {
    const free = (p: { x: number; z: number }): boolean => !floor.isObstacle(p.x, p.z) && floor.hasFloor(p.x, p.z);
    // from the far spot towards the centre, on the + side first, then on the - side
    const candidates = [1, -1].flatMap((side) =>
      Array.from({ length: options.startSteps + 1 }, (_, k) => at(side * (far - ((far - near) * k) / options.startSteps))),
    );
    spot = candidates.find(free) ?? floor.nearestFree(center.x, center.z) ?? at(near);
  }
  const y = floor?.eyeYAt(spot.x, spot.z) ?? center.y;
  const position = { x: spot.x, y, z: spot.z };
  // the orbit needs a target apart from the camera: standing on the centre, look along the axis
  const onCenter = Math.hypot(spot.x - center.x, spot.z - center.z) < near / 2;
  const ahead = at(-Math.max(near, options.startMinUnits * unit));
  const target = onCenter
    ? { x: spot.x + ahead.x - center.x, y, z: spot.z + ahead.z - center.z }
    : { x: center.x, y, z: center.z };
  return { position, target, yaw: yawTowards(position, target) };
}
