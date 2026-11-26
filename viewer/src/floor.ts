// SPDX-License-Identifier: AGPL-3.0-or-later
// Coarse floor and obstacle map for the walk mode (KAN-43).
//
// The scene is y-up (SPZ is RUB) but not metric yet (AprilTag scale: KAN-27), so every height is
// relative to the room height: floor and ceiling are low/high percentiles of the splat centres,
// the eye height is a fraction of the floor-to-ceiling distance. The x/z plane is split into a
// grid; per cell we keep the local floor (low percentile of the points in the lower half of the
// room) and how many points lie in the body band (knee to head). Many points in the body band
// mean a wall or furniture: the walker may not enter such a cell. Assumes the reconstruction is
// roughly level (camera held upright during capture); orbit mode works regardless.

export interface FloorMapOptions {
  /** Grid cells along the longer horizontal side of the scene. */
  readonly cells: number;
  /** Percentiles (0..1) of all y values that define floor and ceiling. */
  readonly floorPercentile: number;
  readonly ceilingPercentile: number;
  /** Percentile range (0..1) of x/z that bounds the walkable area (drops floaters). */
  readonly boundsPercentile: number;
  /** Eye height as a fraction of the room height (1.6 m in a 2.5 m room = 0.64). */
  readonly eyeHeightRatio: number;
  /** Body band (fractions of the room height above the local floor) used for obstacles. */
  readonly bodyBandLow: number;
  readonly bodyBandHigh: number;
  /** A cell is an obstacle if at least this share of its points lies in the body band ... */
  readonly obstacleShare: number;
  /** ... and the band holds at least this share of the median point count of non-empty cells. */
  readonly obstacleMinDensity: number;
  /** Largest floor step (fraction of the room height) the walker climbs. */
  readonly maxStepRatio: number;
  /** Fewer splat centres than this: no map (too little to tell floor from ceiling). */
  readonly minPoints: number;
  /** Lower-half points a cell needs for a local floor. */
  readonly minFloorPoints: number;
  /** Percentile (0..1) of a cell's lower-half points used as its local floor. */
  readonly cellFloorPercentile: number;
  /** Body-band points a cell needs at least to count as an obstacle. */
  readonly minObstaclePoints: number;
}

export const DEFAULT_FLOOR_OPTIONS: FloorMapOptions = {
  cells: 64,
  floorPercentile: 0.03,
  ceilingPercentile: 0.97,
  boundsPercentile: 0.01,
  eyeHeightRatio: 0.64,
  bodyBandLow: 0.25,
  bodyBandHigh: 0.85,
  obstacleShare: 0.3,
  obstacleMinDensity: 0.2,
  maxStepRatio: 0.15,
  minPoints: 100,
  minFloorPoints: 3,
  cellFloorPercentile: 0.09,
  minObstaclePoints: 3,
};

/** Value at quantile q (0..1) of an already sorted array. */
export function quantileSorted(sorted: ArrayLike<number>, q: number): number {
  if (sorted.length === 0) throw new Error("quantile of an empty array");
  const pos = Math.min(Math.max(q, 0), 1) * (sorted.length - 1);
  const lo = Math.floor(pos);
  const hi = Math.min(lo + 1, sorted.length - 1);
  const a = sorted[lo] as number;
  const b = sorted[hi] as number;
  return a + (b - a) * (pos - lo);
}

function sortedCopy(values: Float32Array): Float32Array {
  return Float32Array.from(values).sort();
}

export class FloorMap {
  private constructor(
    readonly floorY: number,
    readonly ceilingY: number,
    readonly minX: number,
    readonly minZ: number,
    readonly cellSize: number,
    readonly nx: number,
    readonly nz: number,
    /** Local floor per cell, NaN where the cell has no floor points. */
    private readonly cellFloor: Float32Array,
    private readonly obstacle: Uint8Array,
    private readonly options: FloorMapOptions,
  ) {}

  get roomHeight(): number {
    return this.ceilingY - this.floorY;
  }

  get eyeHeight(): number {
    return this.roomHeight * this.options.eyeHeightRatio;
  }

  get maxStep(): number {
    return this.roomHeight * this.options.maxStepRatio;
  }

  /** Horizontal centre of the walkable area. */
  get center(): { x: number; z: number } {
    return {
      x: this.minX + (this.nx * this.cellSize) / 2,
      z: this.minZ + (this.nz * this.cellSize) / 2,
    };
  }

  /**
   * Builds the map from interleaved splat centres (x, y, z, x, y, z, ...). Returns null if the
   * scene is too small or flat to tell floor from ceiling.
   */
  static fromPositions(
    positions: Float32Array,
    options: FloorMapOptions = DEFAULT_FLOOR_OPTIONS,
  ): FloorMap | null {
    const count = Math.floor(positions.length / 3);
    if (count < options.minPoints) return null;
    const xs = new Float32Array(count);
    const ys = new Float32Array(count);
    const zs = new Float32Array(count);
    for (let i = 0; i < count; i++) {
      xs[i] = positions[3 * i] as number;
      ys[i] = positions[3 * i + 1] as number;
      zs[i] = positions[3 * i + 2] as number;
    }
    const sy = sortedCopy(ys);
    const floorY = quantileSorted(sy, options.floorPercentile);
    const ceilingY = quantileSorted(sy, options.ceilingPercentile);
    const height = ceilingY - floorY;
    if (!(height > 0)) return null;

    const sx = sortedCopy(xs);
    const sz = sortedCopy(zs);
    const minX = quantileSorted(sx, options.boundsPercentile);
    const maxX = quantileSorted(sx, 1 - options.boundsPercentile);
    const minZ = quantileSorted(sz, options.boundsPercentile);
    const maxZ = quantileSorted(sz, 1 - options.boundsPercentile);
    const span = Math.max(maxX - minX, maxZ - minZ);
    if (!(span > 0)) return null;
    const cellSize = span / options.cells;
    const nx = Math.max(1, Math.ceil((maxX - minX) / cellSize));
    const nz = Math.max(1, Math.ceil((maxZ - minZ) / cellSize));

    // Pass 1: lower-half points per cell -> local floor (low percentile, via sorting per cell).
    const lowerHalf = floorY + height / 2;
    const cellOf = (x: number, z: number): number => {
      const ix = Math.floor((x - minX) / cellSize);
      const iz = Math.floor((z - minZ) / cellSize);
      if (ix < 0 || iz < 0 || ix >= nx || iz >= nz) return -1;
      return iz * nx + ix;
    };
    const buckets: number[][] = Array.from({ length: nx * nz }, () => []);
    for (let i = 0; i < count; i++) {
      const y = ys[i] as number;
      if (y > lowerHalf) continue;
      const c = cellOf(xs[i] as number, zs[i] as number);
      if (c >= 0) (buckets[c] as number[]).push(y);
    }
    const cellFloor = new Float32Array(nx * nz).fill(Number.NaN);
    buckets.forEach((bucket, c) => {
      if (bucket.length < options.minFloorPoints) return;
      bucket.sort((a, b) => a - b);
      cellFloor[c] = Math.max(floorY, quantileSorted(bucket, options.cellFloorPercentile));
    });

    // Pass 2: points in the body band above the local (or global) floor -> obstacles. Walls and
    // furniture put a large share of their points there, open floor only the odd floater.
    const band = new Uint32Array(nx * nz);
    const total = new Uint32Array(nx * nz);
    for (let i = 0; i < count; i++) {
      const c = cellOf(xs[i] as number, zs[i] as number);
      if (c < 0) continue;
      total[c] = (total[c] as number) + 1;
      const local = cellFloor[c] as number;
      const base = Number.isNaN(local) ? floorY : local;
      const rel = ((ys[i] as number) - base) / height;
      if (rel >= options.bodyBandLow && rel <= options.bodyBandHigh) band[c] = (band[c] as number) + 1;
    }
    const nonEmpty = Float32Array.from([...total].filter((n) => n > 0)).sort();
    const minBand = Math.max(options.minObstaclePoints, options.obstacleMinDensity * quantileSorted(nonEmpty, 0.5));
    const obstacle = new Uint8Array(nx * nz);
    band.forEach((n, c) => {
      obstacle[c] = n >= minBand && n >= options.obstacleShare * (total[c] as number) ? 1 : 0;
    });
    return new FloorMap(floorY, ceilingY, minX, minZ, cellSize, nx, nz, cellFloor, obstacle, options);
  }

  private cell(x: number, z: number): number {
    const ix = Math.floor((x - this.minX) / this.cellSize);
    const iz = Math.floor((z - this.minZ) / this.cellSize);
    if (ix < 0 || iz < 0 || ix >= this.nx || iz >= this.nz) return -1;
    return iz * this.nx + ix;
  }

  /** Local floor height; the global floor where the cell has no floor points; null outside. */
  floorAt(x: number, z: number): number | null {
    const c = this.cell(x, z);
    if (c < 0) return null;
    const local = this.cellFloor[c] as number;
    return Number.isNaN(local) ? this.floorY : local;
  }

  /** Camera height for the walker at (x, z); null outside the scene. */
  eyeYAt(x: number, z: number): number | null {
    const floor = this.floorAt(x, z);
    return floor === null ? null : floor + this.eyeHeight;
  }

  isObstacle(x: number, z: number): boolean {
    const c = this.cell(x, z);
    return c < 0 || this.obstacle[c] === 1;
  }

  /** Whether the cell at (x, z) has its own floor points (not just the global floor). */
  hasFloor(x: number, z: number): boolean {
    const c = this.cell(x, z);
    return c >= 0 && !Number.isNaN(this.cellFloor[c] as number);
  }

  /**
   * Whether the walker may make one short step (at most half a cell, see `walk`) from
   * (fromX, fromZ) to (toX, toZ): the target must lie inside the scene, must not be an obstacle
   * (a walker standing in one can only step out of it) and must not be a floor step higher
   * than `maxStep`.
   */
  canMove(fromX: number, fromZ: number, toX: number, toZ: number): boolean {
    const target = this.floorAt(toX, toZ);
    if (target === null) return false;
    if (this.isObstacle(toX, toZ)) return false;
    const current = this.floorAt(fromX, fromZ);
    return current === null || target - current <= this.maxStep;
  }

  /**
   * The free spot closest to (x, z), e.g. to place the walker when switching modes. Only cells
   * with their own floor points count, so the walker does not land in an empty corner of the
   * bounding box (outside an L-shaped flat).
   */
  nearestFree(x: number, z: number): { x: number; z: number } | null {
    if (!this.isObstacle(x, z) && this.hasFloor(x, z)) return { x, z };
    let best: { x: number; z: number } | null = null;
    let bestDist = Infinity;
    for (let iz = 0; iz < this.nz; iz++) {
      for (let ix = 0; ix < this.nx; ix++) {
        const c = iz * this.nx + ix;
        if (this.obstacle[c] === 1 || Number.isNaN(this.cellFloor[c] as number)) continue;
        const cx = this.minX + (ix + 0.5) * this.cellSize;
        const cz = this.minZ + (iz + 0.5) * this.cellSize;
        const d = (cx - x) ** 2 + (cz - z) ** 2;
        if (d < bestDist) {
          bestDist = d;
          best = { x: cx, z: cz };
        }
      }
    }
    return best;
  }
}
