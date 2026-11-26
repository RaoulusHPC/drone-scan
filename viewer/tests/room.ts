// SPDX-License-Identifier: AGPL-3.0-or-later
// Synthetic test room (y-up): 5 m x 4 m floor, 2.5 m high, walls on all sides and a
// 1 m x 1 m cabinet (2 m high) at x = 3.5..4.5, z = 0.5..1.5. Deterministic points.

export const ROOM = { width: 5, depth: 4, height: 2.5 } as const;
export const CABINET = { x0: 3.5, x1: 4.5, z0: 0.5, z1: 1.5, height: 2 } as const;

/** Deterministic pseudo-random numbers in [0, 1). */
export function rng(seed: number): () => number {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 2 ** 32;
  };
}

export function roomPositions(perSurface = 4000, seed = 1): Float32Array {
  const r = rng(seed);
  const pts: number[] = [];
  const { width: w, depth: d, height: h } = ROOM;
  for (let i = 0; i < perSurface; i++) {
    pts.push(r() * w, 0, r() * d); // floor
    pts.push(r() * w, h, r() * d); // ceiling
    pts.push(0, r() * h, r() * d); // walls
    pts.push(w, r() * h, r() * d);
    pts.push(r() * w, r() * h, 0);
    pts.push(r() * w, r() * h, d);
  }
  const c = CABINET;
  for (let i = 0; i < perSurface / 4; i++) {
    const t = r();
    const y = r() * c.height;
    pts.push(c.x0 + t * (c.x1 - c.x0), y, c.z0); // cabinet sides
    pts.push(c.x0 + t * (c.x1 - c.x0), y, c.z1);
    pts.push(c.x0, y, c.z0 + t * (c.z1 - c.z0));
    pts.push(c.x1, y, c.z0 + t * (c.z1 - c.z0));
    pts.push(c.x0 + r() * (c.x1 - c.x0), c.height, c.z0 + r() * (c.z1 - c.z0)); // top
  }
  return Float32Array.from(pts);
}
