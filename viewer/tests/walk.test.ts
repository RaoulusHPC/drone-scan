// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FloorMap } from "../src/floor";
import { MAX_PITCH, horizontalAxes, look, placeWalker, walk } from "../src/walk";
import { CABINET, roomPositions } from "./room";

const map = FloorMap.fromPositions(roomPositions(20000)) as FloorMap;

describe("walk mode", () => {
  it("looks along -z at yaw 0 and has the right vector on +x", () => {
    const a = horizontalAxes(0);
    expect(a.fx).toBeCloseTo(0);
    expect(a.fz).toBeCloseTo(-1);
    expect(a.rx).toBeCloseTo(1);
    expect(a.rz).toBeCloseTo(0);
  });

  it("turns right on a right drag and clamps the pitch", () => {
    const s = { x: 0, y: 0, z: 0, yaw: 0, pitch: 0 };
    expect(look(s, 100, 0, 0.01).yaw).toBeCloseTo(-1);
    expect(look(s, 0, -100000, 0.01).pitch).toBeCloseTo(MAX_PITCH);
  });

  it("keeps eye height above the floor while walking", () => {
    /** Given a walker in the room, When it walks forward, Then it moves and stays at eye height. */
    const start = placeWalker(2, 3, 0, 0, map);
    const next = walk(start, 0.5, 0, map);
    expect(next.z).toBeCloseTo(start.z - 0.5);
    expect(next.y).toBeCloseTo(map.eyeHeight, 1);
  });

  it("does not walk through the cabinet but slides along it", () => {
    /** Given a walker left of the cabinet looking diagonally into it, When it walks, Then it only slides along z. */
    const yaw = -Math.PI / 4; // forward = (+x, -z) diagonal
    const s = { x: CABINET.x0 - 0.1, y: 1.6, z: 1.2, yaw, pitch: 0 };
    const next = walk(s, 0.3, 0, map);
    expect(next.x).toBeLessThan(CABINET.x0);
    expect(next.z).toBeLessThan(s.z);
  });

  it("does not jump over the cabinet with one long step", () => {
    /** Given a walker in front of the cabinet, When one step longer than the cabinet is made, Then it stops before it. */
    const s = { x: CABINET.x0 - 0.2, y: 1.6, z: 1, yaw: -Math.PI / 2, pitch: 0 }; // facing +x
    const next = walk(s, 1.5, 0, map);
    expect(next.x).toBeLessThan(CABINET.x0);
    expect(next.x).toBeGreaterThan(s.x);
  });

  it("moves freely without a floor map", () => {
    const s = { x: 0, y: 5, z: 0, yaw: 0, pitch: 0 };
    expect(walk(s, 1, 1, null)).toMatchObject({ x: 1, y: 5, z: -1 });
  });

  it("places the walker on a free spot at eye height", () => {
    const p = placeWalker(4, 1, 0.3, 9, map);
    expect(map.isObstacle(p.x, p.z)).toBe(false);
    expect(p.y).toBeCloseTo(map.eyeHeight, 1);
    expect(p.yaw).toBe(0.3);
  });
});
