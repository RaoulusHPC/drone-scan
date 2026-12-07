// SPDX-License-Identifier: AGPL-3.0-or-later
// Adaptive render quality (KAN-87, KAN-95): the viewer starts with full quality (all splats, the
// highest pixel ratio) and lowers it only when the measured frame rate misses the target for good.
// Two axes: the pixel ratio and Spark's splat budget. Which one helps depends on the device and the
// scene (pixel bound or splat bound), so the rule finds out: after each step down it measures the
// gain, and an axis whose step brought less than gainMin is left alone from then on. It starts with
// the pixel ratio. Raising undoes the steps in reverse order, with hysteresis. Pure logic.
//
// Single long frames (sorting, LoD switches, a stalled software renderer: once 12 s in CI) are not
// load: per window, the longest frame is left out if it took more than outlierFactor x the median
// (one only: recurring hitches are load), and lowering needs lowerWindows windows in a row below
// the minimum (or a mean below the target over meanWindows windows). The frame rate is measured
// only while the camera moves; standing still shows the full pixel ratio (the splat budget stays,
// switching it costs a frame of its own).

/** Steps of both axes, best first: pixel ratios, and budgets (null = all splats). */
export interface QualityAxes {
  readonly ratios: readonly number[];
  readonly budgets: readonly (number | null)[];
}

export type Axis = "ratio" | "budget";

export interface AdaptiveOptions {
  /** Target mean frame rate (Q-7) ... */
  readonly targetFps: number;
  /** ... and lowest frame rate of lowerWindows windows in a row. */
  readonly minFps: number;
  /** Above this (every window of raiseWindows) the quality rises one step. One pixel ratio step
   *  lowers the cost by stepCost, so a step down from just below targetFps lands at about
   *  targetFps / stepCost: raiseFps must lie above that (hysteresis). */
  readonly raiseFps: number;
  /** Lower only below targetFps x this: a display capped at the target (30 Hz) is not too slow. */
  readonly meanTolerance: number;
  /** Cost factor of one pixel ratio step (RATIO_STEP^2): the largest gain of a step, for the
   *  hysteresis check. */
  readonly stepCost: number;
  /** A step down that raises the frame rate by less than this factor shows that its axis is not
   *  the bottleneck. */
  readonly gainMin: number;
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
  /** A state reached from below is on probation until probeWindows windows were measured on it
   *  (counted while moving, pauses do not end it). Left during probation, it is locked for
   *  lockSeconds, doubled on every repeat: no pendulum, e.g. between LoD on and off. */
  readonly probeWindows: number;
  readonly lockSeconds: number;
}

export const TARGET_FPS = 30;
export const MIN_FPS = 24;
export const RAISE_FPS = 45;
/** Pixel ratio step (render.ts): one step changes the pixel count by 0.72. */
export const RATIO_STEP = 0.85;

export const DEFAULT_ADAPTIVE: AdaptiveOptions = {
  targetFps: TARGET_FPS,
  minFps: MIN_FPS,
  raiseFps: RAISE_FPS,
  meanTolerance: 0.95,
  stepCost: RATIO_STEP ** 2,
  gainMin: 1.08,
  windowSeconds: 0.5,
  windowFrames: 3,
  outlierFactor: 4,
  maxOutliers: 1,
  lowerWindows: 2,
  meanWindows: 4,
  raiseWindows: 6,
  settleSeconds: 0.5,
  stillSeconds: 0.5,
  probeWindows: 8,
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
const sum = (ws: readonly WindowResult[]): WindowResult =>
  ws.reduce((a, w) => ({ frames: a.frames + w.frames, seconds: a.seconds + w.seconds }), { frames: 0, seconds: 0 });

export class AdaptiveQuality {
  /** Steps taken down per axis. */
  private step: Record<Axis, number> = { ratio: 0, budget: 0 };
  /** Steps down in order (raising undoes the last one first). */
  private taken: Axis[] = [];
  /** Whether an axis may help: false once one of its steps brought less than gainMin. */
  private helps: Record<Axis, boolean> = { ratio: true, budget: true };
  /** Measured gain per step of an axis (fps factor), once it has shown to help: only then several
   *  steps at once, as many as that gain needs to reach the target. */
  private gain: Record<Axis, number | null> = { ratio: null, budget: null };
  /** Last step down and the frame rate before it, until its gain is measured. */
  private pending: { axis: Axis; fps: number; count: number } | null = null;
  private now = 0;
  private window: number[] = [];
  private windowTime = 0;
  private results: WindowResult[] = [];
  private settle = 0;
  private stillFor = 0;
  private _changes = 0;
  /** State on probation after a raise and the windows measured on it since; until when (and how
   *  often) each state is locked. */
  private probation: { state: string; windows: number } | null = null;
  private lockedUntil = new Map<string, number>();
  private locks = new Map<string, number>();

  constructor(
    readonly axes: QualityAxes,
    private readonly options: AdaptiveOptions = DEFAULT_ADAPTIVE,
  ) {
    if (axes.ratios.length === 0 || axes.budgets.length === 0) throw new Error("no quality steps");
    if (!(options.minFps <= options.targetFps && options.targetFps / options.stepCost < options.raiseFps)) {
      throw new Error("no hysteresis: targetFps / stepCost >= raiseFps");
    }
    this.settle = options.settleSeconds;
  }

  /** Steps down from full quality (both axes): 0 = full quality. */
  get level(): number {
    return this.step.ratio + this.step.budget;
  }

  /** Number of states on the longest way down (both axes at their lowest step). */
  get levels(): number {
    return this.axes.ratios.length + this.axes.budgets.length - 1;
  }

  /** Pixel ratio to render with (the full one while the camera stands still). */
  get ratio(): number {
    const still = this.stillFor >= this.options.stillSeconds;
    return this.axes.ratios[still ? 0 : this.step.ratio] as number;
  }

  /** Splat budget to render with; null = LoD off. */
  get budget(): number | null {
    return this.axes.budgets[this.step.budget] as number | null;
  }

  /** Whether the pixel ratio and the budget have shown to help (tests, stats). */
  get bottleneck(): Readonly<Record<Axis, boolean>> {
    return this.helps;
  }

  /** Number of changes (tests: no oscillation). */
  get changes(): number {
    return this._changes;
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
    const mean = recent.length > 0 ? fpsOf(sum(recent)) : Infinity;
    // gain of the last step down, once there is a measurement on the new state: a step that did
    // not help is taken back (it would cost detail for nothing), its axis is left alone from now on
    let undone = false;
    if (this.pending && below.length > 0) {
      const { axis, fps, count } = this.pending;
      this.pending = null;
      const gain = fpsOf(sum(r)) / fps;
      if (gain < o.gainMin) {
        this.helps[axis] = false;
        this.step[axis] -= count;
        this.taken.splice(-count);
        undone = true;
      } else {
        this.gain[axis] = gain ** (1 / count);
      }
    }
    const lower = (below.length > 0 && below.every((w) => fpsOf(w) < o.minFps)) || mean < o.targetFps * o.meanTolerance;
    // probation counts only windows in which both checks could run (enough history)
    if (this.probation && !lower && r.length >= o.meanWindows && ++this.probation.windows >= o.probeWindows) {
      this.probation = null;
    }
    if (lower) {
      const axis = this.axisDown();
      if (axis === null) {
        if (undone) this.changed();
        return;
      }
      const fps = Math.min(mean, ...below.map(fpsOf));
      // far too slow: several steps at once on an axis that has helped, as many as its measured
      // gain per step needs to reach the target
      const perStep = this.gain[axis];
      const steps = perStep === null ? 1 : Math.max(1, Math.ceil(Math.log(o.targetFps / fps) / Math.log(perStep)));
      this.lockIfProbe();
      const count = Math.min(steps, this.room(axis));
      this.pending = { axis, fps: fpsOf(sum(r)), count };
      this.step[axis] += count;
      for (let i = 0; i < count; i++) this.taken.push(axis);
      this.changed();
      return;
    }
    if (undone) {
      this.changed();
      return;
    }
    const above = last(o.raiseWindows);
    const axis = this.taken[this.taken.length - 1];
    if (axis && above.length > 0 && above.every((w) => fpsOf(w) > o.raiseFps)) {
      this.step[axis]--;
      const state = this.state();
      if ((this.lockedUntil.get(state) ?? -Infinity) > this.now) {
        this.step[axis]++;
        return;
      }
      this.taken.pop();
      this.changed();
      this.probation = { state, windows: 0 };
    }
  }

  /** Steps left on an axis. */
  private room(axis: Axis): number {
    const steps = axis === "ratio" ? this.axes.ratios.length : this.axes.budgets.length;
    return steps - 1 - this.step[axis];
  }

  /** Axis for the next step down: the pixel ratio first, never one that did not help; null at the
   *  bottom or when neither helps (lowering would cost detail for nothing). */
  private axisDown(): Axis | null {
    return (["ratio", "budget"] as const).find((a) => this.room(a) > 0 && this.helps[a]) ?? null;
  }

  private state(): string {
    return `${this.step.ratio},${this.step.budget}`;
  }

  /** Leaving a state on probation: lock it (doubling on repeats). */
  private lockIfProbe(): void {
    const probe = this.probation;
    this.probation = null;
    if (probe?.state !== this.state()) return;
    const n = (this.locks.get(probe.state) ?? 0) + 1;
    this.locks.set(probe.state, n);
    this.lockedUntil.set(probe.state, this.now + this.options.lockSeconds * 2 ** (n - 1));
  }

  private changed(): void {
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
