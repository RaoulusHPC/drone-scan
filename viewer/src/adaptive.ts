// SPDX-License-Identifier: AGPL-3.0-or-later
// Adaptive render quality (KAN-87, KAN-95): the viewer starts with full quality (all splats, the
// highest pixel ratio) and steps down a ladder of quality levels only when the measured frame rate
// misses the target for good: first the pixel ratio, then Spark's splat budget. It steps up again
// with hysteresis. Pure logic.
//
// Single long frames (sorting, LoD switches, a stalled software renderer: once 12 s in CI) are not
// load: per window of about one second, the longest frame is left out if it took more than
// outlierFactor x the median (one only: recurring hitches are load), and lowering needs two
// windows in a row below the minimum (or a mean below the target over several windows). The frame rate is measured only while the camera moves; standing still shows
// the full pixel ratio (the splat budget stays, switching it costs a frame of its own).

export interface QualityLevel {
  readonly ratio: number;
  /** Splat budget of Spark's LoD; null = LoD off, all splats. */
  readonly budget: number | null;
}

export interface AdaptiveOptions {
  /** Target mean frame rate (Q-7) ... */
  readonly targetFps: number;
  /** ... and lowest frame rate of a one-second window. */
  readonly minFps: number;
  /** Above this (every window of RAISE_WINDOWS) the quality rises one level. One pixel ratio step
   *  lowers the cost by stepCost, so a step down from just below targetFps lands at about
   *  targetFps / stepCost: raiseFps must lie above that (hysteresis). */
  readonly raiseFps: number;
  /** Lower only below targetFps x this: a display capped at the target (30 Hz) is not too slow. */
  readonly meanTolerance: number;
  /** Cost factor of one pixel ratio step (RATIO_STEP^2); used to skip several levels when far too slow. */
  readonly stepCost: number;
  /** Measurement window, in s, and the frames it needs at least (a median needs a few). */
  readonly windowSeconds: number;
  readonly windowFrames: number;
  /** Frames longer than this multiple of the window's median are outliers, not load ... */
  readonly outlierFactor: number;
  /** ... at most this many per window (the longest). */
  readonly maxOutliers: number;
  /** Lower after this many windows in a row below minFps, or when the mean of the last
   *  meanWindows windows is below targetFps. */
  readonly lowerWindows: number;
  readonly meanWindows: number;
  /** Raise after this many windows in a row above raiseFps. */
  readonly raiseWindows: number;
  /** After a change (or a restart of the movement) frames are not measured for this long, in s:
   *  the new level settles first, and the hitch of the switch itself is not counted. */
  readonly settleSeconds: number;
  /** Standing still this long shows the full pixel ratio, in s. */
  readonly stillSeconds: number;
  /** A level reached from below is on probation until probeWindows windows were measured on it
   *  (counted while moving, pauses do not end it). Left during probation, it is locked for
   *  lockSeconds, doubled on every repeat: no pendulum, e.g. between LoD on and off. */
  readonly probeWindows: number;
  readonly lockSeconds: number;
}

export const TARGET_FPS = 30;
export const MIN_FPS = 24;
export const RAISE_FPS = 45;
/** Pixel ratio step of the quality ladder (render.ts): one step changes the pixel count by 0.72. */
export const RATIO_STEP = 0.85;

export const DEFAULT_ADAPTIVE: AdaptiveOptions = {
  targetFps: TARGET_FPS,
  minFps: MIN_FPS,
  raiseFps: RAISE_FPS,
  meanTolerance: 0.95,
  stepCost: RATIO_STEP ** 2,
  windowSeconds: 1,
  windowFrames: 3,
  outlierFactor: 4,
  maxOutliers: 1,
  lowerWindows: 2,
  meanWindows: 3,
  raiseWindows: 3,
  settleSeconds: 1,
  stillSeconds: 0.5,
  probeWindows: 4,
  lockSeconds: 30,
};

/** Options for another target frame rate (`&target=`): minimum and raise threshold scale along. */
export function optionsForTarget(target: number | null): AdaptiveOptions {
  if (target === null) return DEFAULT_ADAPTIVE;
  return {
    ...DEFAULT_ADAPTIVE,
    targetFps: target,
    minFps: (target * MIN_FPS) / TARGET_FPS,
    raiseFps: (target * RAISE_FPS) / TARGET_FPS,
  };
}

/** Robust frame rate of one window: frames and time without the outliers. */
interface WindowResult {
  readonly frames: number;
  readonly seconds: number;
}

/** Frames and time of `times` (frame durations in s) without the longest `maxOutliers` frames
 *  above factor x median. */
export function robustWindow(times: readonly number[], outlierFactor: number, maxOutliers: number): WindowResult {
  const sorted = [...times].sort((a, b) => a - b);
  const median = sorted[Math.floor((sorted.length - 1) / 2)] as number;
  let drop = 0;
  while (drop < maxOutliers && (sorted[sorted.length - 1 - drop] as number) > outlierFactor * median) drop++;
  const kept = sorted.slice(0, sorted.length - drop);
  return { frames: kept.length, seconds: kept.reduce((s, t) => s + t, 0) };
}

const fpsOf = (w: WindowResult): number => (w.seconds > 0 ? w.frames / w.seconds : Infinity);

export class AdaptiveQuality {
  private _level = 0;
  private now = 0;
  private window: number[] = [];
  private windowTime = 0;
  private results: WindowResult[] = [];
  private settle = 0;
  private stillFor = 0;
  private _changes = 0;
  /** Level on probation after a raise and the windows measured on it since; until when (and how
   *  often) each level is locked. */
  private probation: { level: number; windows: number } | null = null;
  private lockedUntil = new Map<number, number>();
  private locks = new Map<number, number>();

  constructor(
    readonly levels: readonly QualityLevel[],
    private readonly options: AdaptiveOptions = DEFAULT_ADAPTIVE,
  ) {
    if (levels.length === 0) throw new Error("no quality levels");
    if (!(options.minFps <= options.targetFps && options.targetFps / options.stepCost < options.raiseFps)) {
      throw new Error("no hysteresis: targetFps / stepCost >= raiseFps");
    }
    this.settle = options.settleSeconds;
  }

  /** Index into `levels`: 0 = full quality. */
  get level(): number {
    return this._level;
  }

  /** Pixel ratio to render with (the full one while the camera stands still). */
  get ratio(): number {
    const full = this.levels[0] as QualityLevel;
    return this.stillFor >= this.options.stillSeconds ? full.ratio : this.current.ratio;
  }

  /** Splat budget to render with; null = LoD off. */
  get budget(): number | null {
    return this.current.budget;
  }

  /** Number of level changes (tests: no oscillation). */
  get changes(): number {
    return this._changes;
  }

  private get current(): QualityLevel {
    return this.levels[this._level] as QualityLevel;
  }

  /** Feeds one frame (duration in s, whether the camera moved). */
  update(dt: number, moving: boolean): void {
    const o = this.options;
    if (!(dt > 0)) return;
    this.now += dt;
    if (!moving) {
      this.stillFor += dt;
      return;
    }
    if (this.stillFor >= o.stillSeconds) {
      // movement after a real stop: the pixel ratio changes back, measure afresh (short pauses,
      // e.g. a resting finger, keep the running measurement)
      this.restart();
    }
    this.stillFor = 0;
    if (this.settle > 0) {
      this.settle -= dt;
      return;
    }
    this.window.push(dt);
    this.windowTime += dt;
    if (this.windowTime < o.windowSeconds || this.window.length < o.windowFrames) return;
    this.results.push(robustWindow(this.window, o.outlierFactor, o.maxOutliers));
    this.window = [];
    this.windowTime = 0;
    this.decide();
  }

  private decide(): void {
    const o = this.options;
    const r = this.results;
    const last = (n: number): WindowResult[] => (r.length >= n ? r.slice(-n) : []);
    const below = last(o.lowerWindows);
    const recent = last(o.meanWindows);
    const mean = recent.length > 0 ? fpsOf(recent.reduce((a, w) => ({ frames: a.frames + w.frames, seconds: a.seconds + w.seconds }))) : Infinity;
    const lower = (below.length > 0 && below.every((w) => fpsOf(w) < o.minFps)) || mean < o.targetFps * o.meanTolerance;
    // probation counts only windows in which both checks could run (enough history)
    if (this.probation && !lower && r.length >= o.meanWindows && ++this.probation.windows >= o.probeWindows) {
      this.probation = null;
    }
    if (lower && this._level < this.levels.length - 1) {
      // far too slow (e.g. software rendering): several levels at once, one per factor stepCost
      const fps = Math.min(mean, ...below.map(fpsOf));
      const steps = Math.max(1, Math.floor(Math.log(o.targetFps / fps) / Math.log(1 / o.stepCost)));
      this.lockIfProbe();
      this.change(Math.min(this.levels.length - 1, this._level + steps));
      return;
    }
    const above = last(o.raiseWindows);
    if (above.length > 0 && above.every((w) => fpsOf(w) > o.raiseFps) && this._level > 0) {
      const next = this._level - 1;
      if ((this.lockedUntil.get(next) ?? -Infinity) > this.now) return;
      this.change(next);
      this.probation = { level: next, windows: 0 };
    }
  }

  /** Leaving a level on probation: lock it (doubling on repeats). */
  private lockIfProbe(): void {
    const probe = this.probation;
    this.probation = null;
    if (probe?.level !== this._level) return;
    const n = (this.locks.get(this._level) ?? 0) + 1;
    this.locks.set(this._level, n);
    this.lockedUntil.set(this._level, this.now + this.options.lockSeconds * 2 ** (n - 1));
  }

  private change(level: number): void {
    this._level = level;
    this._changes++;
    this.restart();
  }

  private restart(): void {
    this.window = [];
    this.windowTime = 0;
    this.results = [];
    this.settle = this.options.settleSeconds;
  }
}
