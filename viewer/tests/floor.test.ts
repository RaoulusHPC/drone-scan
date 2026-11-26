// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FloorMap, quantileSorted } from "../src/floor";
import { CABINET, ROOM, roomPositions } from "./room";

describe("quantileSorted", () => {
  it("interpolates between neighbours", () => {
    expect(quantileSorted([0, 10], 0.5)).toBe(5);
    expect(quantileSorted([1, 2, 3], 0)).toBe(1);
    expect(quantileSorted([1, 2, 3], 1)).toBe(3);
  });
});

describe("FloorMap (AC 1: walk mode at eye height with coarse floor collision)", () => {
  const map = FloorMap.fromPositions(roomPositions()) as FloorMap;

  it("finds floor, ceiling and an eye height relative to the room height", () => {
    /** Given a synthetic 2.5 m room, When the map is built, Then the eye height is about 1.6 m. */
    expect(map).not.toBeNull();
    expect(map.floorY).toBeCloseTo(0, 1);
    expect(map.ceilingY).toBeCloseTo(ROOM.height, 1);
    expect(map.eyeHeight).toBeGreaterThan(1.5);
    expect(map.eyeHeight).toBeLessThan(1.7);
    expect(map.eyeYAt(2, 2)).toBeCloseTo(map.eyeHeight, 1);
  });

  it("lets the walker cross the open floor", () => {
    expect(map.isObstacle(2, 2)).toBe(false);
    expect(map.canMove(1.5, 2, 2.5, 2.5)).toBe(true);
  });

  it("blocks walls, furniture and the outside of the scene", () => {
    /** Given the walker in the open, When it walks into the cabinet or out of the room, Then the move is refused. */
    expect(map.isObstacle((CABINET.x0 + CABINET.x1) / 2, CABINET.z0 + 0.02)).toBe(true);
    expect(map.canMove(3, 1, CABINET.x0 + 0.02, 1)).toBe(false);
    expect(map.canMove(2, 2, ROOM.width + 1, 2)).toBe(false);
    expect(map.canMove(2, 2, 2, -1)).toBe(false);
  });

  it("lets a walker that starts inside an obstacle leave it", () => {
    const inside = { x: CABINET.x0 + 0.02, z: 1 };
    expect(map.isObstacle(inside.x, inside.z)).toBe(true);
    expect(map.canMove(inside.x, inside.z, 2.5, 1)).toBe(true);
  });

  it("finds the nearest free spot", () => {
    expect(map.nearestFree(2, 2)).toEqual({ x: 2, z: 2 });
    const spot = map.nearestFree(4, 1) as { x: number; z: number };
    expect(map.isObstacle(spot.x, spot.z)).toBe(false);
    expect(Math.hypot(spot.x - 4, spot.z - 1)).toBeLessThan(1.5);
  });

  it("returns null for too few points or a flat scene", () => {
    expect(FloorMap.fromPositions(new Float32Array(30))).toBeNull();
    expect(FloorMap.fromPositions(new Float32Array(3000))).toBeNull();
  });
});
