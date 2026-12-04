// SPDX-License-Identifier: AGPL-3.0-or-later
// Coarse floor and obstacle map for the walk mode (KAN-43).
//
// The scene is y-up (SPZ is RUB) but not metric yet (AprilTag scale: KAN-27), so every height is
// relative to the room height. Real scenes carry floaters far outside the room (kurz.mp4: splat
// heights from -165 to +165 units for a room of about 6.4), so plain percentiles do not work:
// floor and ceiling are the two strongest horizontal planes (density peaks of the heights), the
// lower one is the floor. The walkable area is the x/z extent of the splats near
// the floor. The eye height is a fraction of the floor-to-ceiling distance. The x/z plane is
// split into a grid; per cell we keep the local floor (low percentile of the points in the lower
// half of the room) and how many points lie in the body band (knee to head). Many points in the
// body band mean a wall or furniture: the walker may not enter such a cell. Assumes the
// reconstruction is roughly level (camera held upright during capture); orbit mode works
// regardless.

export interface FloorMapOptions {
  /** Grid cells along the longer horizontal side of the scene. */
  readonly cells: number;
  /** Height histogram for floor/ceiling: Tukey fences, quartiles -/+ k x interquartile range (drops floaters). */
  readonly heightFence: number;
  /** How often k is doubled when no second peak lies inside the fences. */
  readonly heightFenceSteps: number;
  /** A second peak must be this many times denser than the valley before it ... */
  readonly peakProminence: number;
  /** ... and hold at least this share of the strongest peak's density ... */
  readonly minPeakShare: number;
  /** ... and lie at least this share of the inner height span (percentiles [q, 1 - q]) away from it. */
  readonly minPeakSeparation: number;
  readonly separationPercentile: number;
  /** Final histogram range: y percentiles [q, 1 - q], after all fences failed. */
  readonly lastRangePercentile: number;
  /** The room must be at least this share of the footprint span high (rejects a low plane such as a
   *  sofa seat as ceiling; a table top over a small room still passes, that limit is documented). */
  readonly minHeightToSpan: number;
  readonly heightBins: number;
  /** A density peak ends where the density drops below this share of its maximum. */
  readonly floorPeakDrop: number;
  /** Splats within this share of the room height around the floor form the footprint ... */
  readonly floorBand: number;
  /** ... whose x/z percentiles [q, 1 - q] plus a margin (share of the span) bound the map. */
  readonly footprintPercentile: number;
  readonly footprintMargin: number;
  /** Splats further than this share of the room height below the floor/above the ceiling are ignored. */
  readonly heightMargin: number;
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
  heightFence: 1.5,
  heightFenceSteps: 4,
  peakProminence: 1.5,
  minPeakShare: 0.05,
  minPeakSeparation: 0.05,
  separationPercentile: 0.1,
  lastRangePercentile: 0.01,
  minHeightToSpan: 0.08,
  heightBins: 400,
  floorPeakDrop: 0.25,
  floorBand: 0.05,
  footprintPercentile: 0.02,
  footprintMargin: 0.1,
  heightMargin: 0.1,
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

/**
 * Floor and ceiling height from the splat heights: the two strongest separate density peaks,
 * the lower one is the floor. The histogram covers the Tukey fences (quartiles -/+ k x IQR);
 * if a dominant floor makes the IQR so small that the ceiling lies outside, k is widened step
 * by step. Null without two peaks.
 */
export function estimateLevels(
  ys: Float32Array,
  options: FloorMapOptions = DEFAULT_FLOOR_OPTIONS,
): { floorY: number; ceilingY: number } | null {
  const sorted = sortedCopy(ys);
  if (sorted.length === 0) return null;
  const q1 = quantileSorted(sorted, 0.25);
  const q3 = quantileSorted(sorted, 0.75);
  const iqr = q3 - q1;
  const ranges: [number, number][] = [];
  for (let i = 0, k = options.heightFence; i < options.heightFenceSteps; i++, k *= 2) {
    ranges.push([Math.max(sorted[0] as number, q1 - k * iqr), Math.min(sorted[sorted.length - 1] as number, q3 + k * iqr)]);
  }
  // last resort independent of the IQR, which is mere floor noise if most splats are floor
  ranges.push([quantileSorted(sorted, options.lastRangePercentile), quantileSorted(sorted, 1 - options.lastRangePercentile)]);
  const minSeparation =
    options.minPeakSeparation *
    (quantileSorted(sorted, 1 - options.separationPercentile) - quantileSorted(sorted, options.separationPercentile));
  for (const [lo, hi] of ranges) {
    const levels = twoPeaks(ys, lo, hi, minSeparation, options);
    if (levels) return levels;
  }
  return null;
}

function twoPeaks(
  ys: Float32Array,
  lo: number,
  hi: number,
  minSeparation: number,
  options: FloorMapOptions,
): { floorY: number; ceilingY: number } | null {
  if (!(hi > lo)) return null;
  const bins = options.heightBins;
  const width = (hi - lo) / bins;
  const counts = new Float64Array(bins);
  for (const y of ys) {
    if (y < lo || y > hi) continue;
    const bin = Math.min(bins - 1, Math.floor((y - lo) / width));
    counts[bin] = (counts[bin] as number) + 1;
  }
  // smooth over three bins so a plane split between two bins still forms one peak
  const smooth = counts.map((_, i) => ((counts[i - 1] ?? 0) + (counts[i] as number) + (counts[i + 1] ?? 0)) / 3);
  const at = (i: number): number => smooth[i] as number;
  const argmax = (from: number, to: number): number => {
    let best = from;
    for (let i = from; i < to; i++) if (at(i) > at(best)) best = i;
    return best;
  };
  const first = argmax(0, bins);
  const limit = options.floorPeakDrop * at(first);
  // walk down to below `limit` and on into the valley, so the flank of the strongest peak is
  // never taken for the second one
  let below = first;
  while (below > 0 && at(below) >= limit) below--;
  while (below > 0 && at(below - 1) <= at(below)) below--;
  let above = first;
  while (above < bins - 1 && at(above) >= limit) above++;
  while (above < bins - 1 && at(above + 1) <= at(above)) above++;
  // a second peak must rise clearly above its valley and not be noise
  const valid = (peak: number, valley: number): boolean =>
    at(peak) >= options.peakProminence * at(valley) && at(peak) >= options.minPeakShare * at(first);
  const lower = below > 0 ? argmax(0, below) : -1;
  const upper = above < bins - 1 ? argmax(above + 1, bins) : -1;
  const candidates = [
    ...(lower >= 0 && valid(lower, below) ? [lower] : []),
    ...(upper >= 0 && valid(upper, above) ? [upper] : []),
  ];
  if (candidates.length === 0) return null;
  const second = candidates.reduce((a, b) => (at(b) > at(a) ? b : a));
  const floorY = lo + (Math.min(first, second) + 0.5) * width;
  const ceilingY = lo + (Math.max(first, second) + 0.5) * width;
  // two peaks within the noise band of one plane are no room
  return ceilingY - floorY >= minSeparation ? { floorY, ceilingY } : null;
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
    const levels = estimateLevels(ys, options);
    if (!levels) return null;
    const { floorY, ceilingY } = levels;
    const height = ceilingY - floorY;
    const yMin = floorY - options.heightMargin * height;
    const yMax = ceilingY + options.heightMargin * height;

    // footprint: x/z extent of the splats near the floor (floaters rarely lie there)
    const near: number[] = [];
    for (let i = 0; i < count; i++) {
      if (Math.abs((ys[i] as number) - floorY) <= options.floorBand * height) near.push(i);
    }
    if (near.length < options.minPoints) return null;
    const sx = Float32Array.from(near, (i) => xs[i] as number).sort();
    const sz = Float32Array.from(near, (i) => zs[i] as number).sort();
    const q = options.footprintPercentile;
    const [x0, x1] = [quantileSorted(sx, q), quantileSorted(sx, 1 - q)];
    const [z0, z1] = [quantileSorted(sz, q), quantileSorted(sz, 1 - q)];
    if (height < options.minHeightToSpan * Math.max(x1 - x0, z1 - z0)) return null;
    const margin = options.footprintMargin * Math.max(x1 - x0, z1 - z0);
    const minX = x0 - margin;
    const maxX = x1 + margin;
    const minZ = z0 - margin;
    const maxZ = z1 + margin;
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
      if (y > lowerHalf || y < yMin) continue;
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
      const y = ys[i] as number;
      if (y < yMin || y > yMax) continue;
      const c = cellOf(xs[i] as number, zs[i] as number);
      if (c < 0) continue;
      total[c] = (total[c] as number) + 1;
      const local = cellFloor[c] as number;
      const base = Number.isNaN(local) ? floorY : local;
      const rel = (y - base) / height;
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
