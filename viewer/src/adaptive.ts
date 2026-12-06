// SPDX-License-Identifier: AGPL-3.0-or-later
// Adaptive render resolution (KAN-87): while the camera moves, the pixel ratio follows the frame
// rate (lower below LOW_FPS, higher above HIGH_FPS, one step at a time and at most once per
// HOLD_SECONDS, so it cannot flicker); when the camera stands still, the full resolution is shown.
// The ratio learned while moving is kept, so the next movement starts at it. Pure logic.

export interface AdaptiveOptions {
  /** Pixel ratio range. */
  readonly min: number;
  readonly max: number;
  /** Below this smoothed fps (while moving) the resolution drops one step ... */
  readonly lowFps: number;
  /** ... above this it rises one step. The gap between both is the hysteresis: one step changes
   *  the pixel count by step^2, so lowFps / step^2 must stay below highFps. */
  readonly highFps: number;
  /** Factor of one step (pixel ratio x step when lowering). */
  readonly step: number;
  /** Smoothing time constant of the frame time, in s. */
  readonly smoothing: number;
  /** At least this long between two changes, in s (the new resolution must settle first). */
  readonly holdSeconds: number;
  /** Standing still this long shows the full resolution, in s. */
  readonly stillSeconds: number;
}

export const DEFAULT_ADAPTIVE: AdaptiveOptions = {
  min: 1,
  max: 2,
  lowFps: 33,
  highFps: 50,
  step: 0.85,
  smoothing: 0.25,
  holdSeconds: 1,
  stillSeconds: 0.5,
};

export class AdaptiveResolution {
  private movingRatio: number;
  private current: number;
  private frameTime: number | null = null;
  private sinceChange = 0;
  private stillFor = 0;
  private _changes = 0;

  constructor(private readonly options: AdaptiveOptions = DEFAULT_ADAPTIVE) {
    if (!(options.min > 0 && options.min <= options.max)) throw new Error("invalid pixel ratio range");
    if (!(options.lowFps / options.step ** 2 < options.highFps)) throw new Error("no hysteresis: lowFps / step^2 >= highFps");
    this.movingRatio = options.max;
    this.current = options.max;
  }

  /** Pixel ratio to render with. */
  get ratio(): number {
    return this.current;
  }

  /** Pixel ratio used while moving (kept while the camera stands still). */
  get learnedRatio(): number {
    return this.movingRatio;
  }

  /** Number of resolution changes while moving (tests: no oscillation). */
  get changes(): number {
    return this._changes;
  }

  /** Feeds one frame (duration in s, whether the camera moved) and returns the pixel ratio. */
  update(dt: number, moving: boolean): number {
    const o = this.options;
    if (!(dt > 0)) return this.current;
    if (!moving) {
      this.stillFor += dt;
      if (this.stillFor >= o.stillSeconds) this.current = o.max;
      return this.current;
    }
    if (this.stillFor >= o.stillSeconds) {
      // movement starts after a real stop: back to the learned ratio, measure afresh (short
      // pauses, e.g. a resting finger, keep the running measurement)
      this.restart();
    }
    this.stillFor = 0;
    this.current = this.movingRatio;
    const k = 1 - Math.exp(-dt / o.smoothing);
    this.frameTime = this.frameTime === null ? dt : this.frameTime + (dt - this.frameTime) * k;
    this.sinceChange += dt;
    if (this.sinceChange < o.holdSeconds) return this.current;
    const fps = 1 / this.frameTime;
    let next = this.movingRatio;
    if (fps < o.lowFps) next = Math.max(o.min, this.movingRatio * o.step);
    else if (fps > o.highFps) next = Math.min(o.max, this.movingRatio / o.step);
    if (next !== this.movingRatio) {
      this.movingRatio = next;
      this.current = next;
      this._changes++;
      this.restart();
    }
    return this.current;
  }

  private restart(): void {
    this.frameTime = null;
    this.sinceChange = 0;
  }
}
