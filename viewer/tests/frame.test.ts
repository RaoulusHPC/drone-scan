// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FloorMap } from "../src/floor";
import { computeFrame, startPose, yawTowards } from "../src/frame";
import { horizontalAxes } from "../src/walk";
import { CABINET, ROOM, rng, roomPositions } from "./room";

/** The synthetic room plus `share` floaters scattered up to ±`reach` units around it. */
function roomWithFloaters(share = 0.1, reach = 150): Float32Array {
  const room = roomPositions(5000);
  const r = rng(7);
  const n = Math.round((room.length / 3) * share);
  const floaters = Array.from({ length: 3 * n }, () => (r() * 2 - 1) * reach);
  return Float32Array.from([...room, ...floaters]);
}

function inside(p: { x: number; y: number; z: number }): boolean {
  return p.x > 0 && p.x < ROOM.width && p.z > 0 && p.z < ROOM.depth && p.y > 0 && p.y < ROOM.height;
}

describe("computeFrame (AC 1)", () => {
  it("starts inside the room at eye height despite floaters", () => {
    /** Given the room plus 10 % floaters up to ±150 units, When the frame is computed, Then camera and target lie in the room at eye height. */
    const positions = roomWithFloaters();
    const floor = FloorMap.fromPositions(positions)!;
    const frame = computeFrame(positions, floor);
    expect(frame.unit).toBeCloseTo(ROOM.height, 0);
    expect(inside(frame.start.position)).toBe(true);
    expect(inside(frame.start.target)).toBe(true);
    expect(frame.start.position.y - floor.floorY).toBeCloseTo(floor.eyeHeight, 1);
    expect(frame.start.target.y).toBeCloseTo(frame.start.position.y, 6); // level view
    // the footprint is the room, not the floater cloud
    expect(frame.footprint.minX).toBeGreaterThan(-0.5);
    expect(frame.footprint.maxX).toBeLessThan(ROOM.width + 0.5);
    expect(frame.footprint.minZ).toBeGreaterThan(-0.5);
    expect(frame.footprint.maxZ).toBeLessThan(ROOM.depth + 0.5);
  });

  it("looks along the longer room axis towards the centre", () => {
    /** Given the 5 m x 4 m room, When the frame is computed, Then the camera stands on the x axis of the centre and faces it. */
    const positions = roomWithFloaters();
    const frame = computeFrame(positions, FloorMap.fromPositions(positions));
    const { position, target, yaw } = frame.start;
    expect(position.z).toBeCloseTo(target.z, 6);
    const distance = Math.abs(position.x - target.x);
    expect(distance).toBeGreaterThan(0.25 * ROOM.width / 2);
    expect(distance).toBeLessThan(ROOM.width / 2);
    const { fx, fz } = horizontalAxes(yaw);
    expect(fx * (target.x - position.x) + fz * (target.z - position.z)).toBeCloseTo(distance, 6);
  });

  it("does not inflate the box without a floor map", () => {
    /** Given no floor map, When the frame is computed, Then unit and centre come from percentiles, not from the floaters. */
    const frame = computeFrame(roomWithFloaters(), null);
    expect(frame.unit).toBeGreaterThan(1.5);
    expect(frame.unit).toBeLessThan(4);
    expect(inside(frame.center)).toBe(true);
    expect(inside(frame.start.position)).toBe(true);
  });

  it("moves the start camera out of furniture", () => {
    /** Given the start spot outside the wall and a cabinet on the way to the centre, When the start pose is computed, Then the camera stands on free floor inside the room. */
    const positions = roomPositions(20000); // dense enough for floor points in every cell
    const floor = FloorMap.fromPositions(positions)!;
    const center = { x: 2.5, y: 1.6, z: 1 }; // the cabinet lies at x = 3.5..4.5, z = 0.5..1.5
    const footprint = { minX: 0, maxX: 10, minZ: 0, maxZ: 2 };
    const pose = startPose(center, footprint, ROOM.height, floor);
    expect(floor.isObstacle(pose.position.x, pose.position.z)).toBe(false);
    expect(floor.hasFloor(pose.position.x, pose.position.z)).toBe(true);
    expect(pose.position.x < CABINET.x0 || pose.position.x > CABINET.x1).toBe(true);
    expect(pose.position.x).toBeGreaterThan(center.x);
    expect(pose.position.x).toBeLessThan(ROOM.width);
  });
});

describe("yawTowards", () => {
  it("matches the walk-mode axes", () => {
    for (const [dx, dz] of [[1, 0], [0, 1], [-1, 0], [0, -1], [1, 1]] as const) {
      const { fx, fz } = horizontalAxes(yawTowards({ x: 0, y: 0, z: 0 }, { x: dx, y: 0, z: dz }));
      const len = Math.hypot(dx, dz);
      expect(fx).toBeCloseTo(dx / len, 6);
      expect(fz).toBeCloseTo(dz / len, 6);
    }
  });
});

describe("startPose fallbacks", () => {
  it("tries the other side of the centre when one side is blocked", () => {
    /** Given the start side lies behind the cabinet and outside the walls, When the pose is computed, Then the camera stands on free floor on the other side. */
    const positions = roomPositions(20000); // dense enough for floor points in every cell
    const floor = FloorMap.fromPositions(positions)!;
    const center = { x: 3.0, y: 1.6, z: 1 };
    // +x side: candidates from 3.0 + 1.4 down to 3.0 + 0.6, all inside the cabinet (3.5..4.5)
    const footprint = { minX: 1.6, maxX: 4.4, minZ: 0.9, maxZ: 1.1 };
    const pose = startPose(center, footprint, ROOM.height, floor, {
      percentile: 0.05,
      startShare: 1,
      startMaxUnits: 1.2,
      startMinUnits: 0.24,
      startSteps: 8,
    });
    expect(pose.position.x).toBeLessThan(center.x);
    expect(floor.isObstacle(pose.position.x, pose.position.z)).toBe(false);
    expect(floor.hasFloor(pose.position.x, pose.position.z)).toBe(true);
    expect(Math.hypot(pose.target.x - pose.position.x, pose.target.z - pose.position.z)).toBeGreaterThan(0.1);
  });
});
