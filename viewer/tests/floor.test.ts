// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { FloorMap, estimateLevels, quantileSorted } from "../src/floor";
import { CABINET, ROOM, roomPositions } from "./room";

describe("quantileSorted", () => {
  it("interpolates between neighbours", () => {
    expect(quantileSorted([0, 10], 0.5)).toBe(5);
    expect(quantileSorted([1, 2, 3], 0)).toBe(1);
    expect(quantileSorted([1, 2, 3], 1)).toBe(3);
  });
});

describe("estimateLevels", () => {
  it("finds floor and ceiling despite floaters far outside the room", () => {
    /** Given a room plus 20 % floaters up to ±150 units, When levels are estimated, Then floor and ceiling are the room planes. */
    const room = roomPositions(5000);
    const floaters = Float32Array.from({ length: room.length / 3 / 5 }, (_, i) => Math.sin(i * 12.9898) * 150);
    const ys = Float32Array.from([...Array.from({ length: room.length / 3 }, (_, i) => room[3 * i + 1] as number), ...floaters]);
    const levels = estimateLevels(ys)!;
    expect(levels.floorY).toBeCloseTo(0, 0);
    expect(levels.ceilingY).toBeCloseTo(ROOM.height, 0);
  });

  it("takes the lower plane as floor even if the ceiling is denser", () => {
    const ys = Float32Array.from([...Array(300).fill(0), ...Array(600).fill(3), ...Array.from({ length: 300 }, (_, i) => (i / 300) * 3)]);
    expect(estimateLevels(ys)).toMatchObject({ floorY: expect.closeTo(0, 1), ceilingY: expect.closeTo(3, 1) });
  });

  it("does not take the flank of the floor peak for the ceiling", () => {
    /** Given a floor peak with a long tail below it (as in kurz.mp4), When estimated, Then the weaker ceiling peak above wins. */
    const tail = Array.from({ length: 3000 }, (_, i) => -3 * (i / 3000) ** 2); // dense near 0, thinning to -3
    const ys = Float32Array.from([...Array(4000).fill(0), ...tail, ...Array(1200).fill(2.5), ...Array.from({ length: 600 }, (_, i) => (i / 600) * 2.5)]);
    expect(estimateLevels(ys)).toMatchObject({ floorY: expect.closeTo(0, 0), ceilingY: expect.closeTo(2.5, 0) });
  });

  it("finds the ceiling when most splats are floor", () => {
    /** Given 80 % noisy floor, 10 % ceiling, 10 % walls, When estimated, Then the IQR-independent last range finds both. */
    const r = (i: number): number => Math.sin(i * 78.233) * 0.02;
    const ys = Float32Array.from([
      ...Array.from({ length: 8000 }, (_, i) => r(i)),
      ...Array(1000).fill(2.5),
      ...Array.from({ length: 1000 }, (_, i) => (i / 1000) * 2.5),
    ]);
    expect(estimateLevels(ys)).toMatchObject({ floorY: expect.closeTo(0, 0), ceilingY: expect.closeTo(2.5, 0) });
  });

  it("returns null for a single plane", () => {
    expect(estimateLevels(new Float32Array(500))).toBeNull();
  });
});

describe("FloorMap (AC 1: walk mode at eye height with coarse floor collision)", () => {
  // dense enough that every 8 cm cell has its own floor points (needed by nearestFree)
  const map = FloorMap.fromPositions(roomPositions(20000)) as FloorMap;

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

  it("lets a walker inside an obstacle step out, but not along inside it", () => {
    const inside = { x: CABINET.x0 + 0.02, z: 1 };
    expect(map.isObstacle(inside.x, inside.z)).toBe(true);
    expect(map.canMove(inside.x, inside.z, CABINET.x0 - 0.2, 1)).toBe(true);
    expect(map.canMove(inside.x, inside.z, inside.x, 1.1)).toBe(false);
  });

  it("places the walker only on cells with floor points", () => {
    /** Given an L-shaped room (one quarter has no floor), When placed in that quarter, Then the spot has floor points. */
    const pts = roomPositions(20000);
    const kept: number[] = [];
    for (let i = 0; i < pts.length; i += 3) {
      const [x, y, z] = [pts[i] as number, pts[i + 1] as number, pts[i + 2] as number];
      if (x < 2 && z < 1.5 && y < 0.1) continue; // no floor in the corner x < 2, z < 1.5
      kept.push(x, y, z);
    }
    const l = FloorMap.fromPositions(Float32Array.from(kept)) as FloorMap;
    const spot = l.nearestFree(0.5, 0.5) as { x: number; z: number };
    expect(l.hasFloor(spot.x, spot.z)).toBe(true);
    expect(spot.x >= 2 || spot.z >= 1.5).toBe(true);
  });

  it("finds the nearest free spot", () => {
    expect(map.nearestFree(2, 2)).toEqual({ x: 2, z: 2 });
    const spot = map.nearestFree(4, 1) as { x: number; z: number };
    expect(map.isObstacle(spot.x, spot.z)).toBe(false);
    expect(Math.hypot(spot.x - 4, spot.z - 1)).toBeLessThan(1.5);
  });

  it("rejects a low plane as ceiling (room too low for its footprint)", () => {
    /** Given a 5 m wide scene without ceiling but with a full-width 0.3 m plane, When mapped, Then there is no map. */
    const pts: number[] = [];
    for (let i = 0; i < 20000; i++) {
      const [x, z] = [(i * 0.6180339) % 5, (i * 0.4142136) % 4];
      pts.push(x, 0, z, x, 0.3, z);
    }
    expect(FloorMap.fromPositions(Float32Array.from(pts))).toBeNull();
  });

  it("returns null for too few points or a flat scene", () => {
    expect(FloorMap.fromPositions(new Float32Array(30))).toBeNull();
    expect(FloorMap.fromPositions(new Float32Array(3000))).toBeNull();
  });
});
