// SPDX-License-Identifier: AGPL-3.0-or-later
// Adaptive render quality (KAN-87, KAN-95): the viewer starts with full quality (all splats, the
// highest pixel ratio) and lowers it only when the measured frame rate misses the target for good.
// Two axes: the pixel ratio and Spark's splat budget. Which one helps depends on the device and the
// scene (pixel bound or splat bound), so the rule finds out: after each step down it measures the
// gain, and an axis whose step brought less than gainMin is left alone from then on. It starts with
// the pixel ratio. Raising undoes the steps in reverse order, with hysteresis. Pure logic.
//
// Single long frames (a LoD switch, a stalled software renderer: once 12 s in CI) are not load:
// the longest frame of a window is left out if it took more than outlierFactor x the median, but
// only one every outlierSeconds. Recurring hitches (e.g. Spark sorting about twice a second, PO
// test 08.12.) are load: hiding one per window made a 21 fps device look like 30 fps. Lowering needs lowerWindows windows in a row below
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
  /** Lower only below targetFps x this (1: the target itself; a display capped at 30 Hz is
   *  handled by the gain check: a step there brings nothing and is taken back). */
  readonly meanTolerance: number;
  /** Cost factor of one pixel ratio step (RATIO_STEP^2): the largest gain of a step, for the
   *  hysteresis check. */
  readonly stepCost: number;
  /** A step down (or several at once) that raises the frame rate by less than this factor in all
   *  (measured over the windows that triggered it and meanWindows windows after) shows that its
   *  axis is not the bottleneck for now. */
  readonly gainMin: number;
  /** Measurement window, in s, and the frames it needs at least (a median needs a few). */
  readonly windowSeconds: number;
  readonly windowFrames: number;
  /** Frames longer than this multiple of the window's median are outliers, not load ... */
  readonly outlierFactor: number;
  /** ... at most this many per window (the longest) ... */
  readonly maxOutliers: number;
  /** ... and at most one every this many seconds: only rare long frames are outliers. */
  readonly outlierSeconds: number;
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
/** Several steps at once on an axis that has helped, as many as its measured gain per step needs;
 *  below this gain (it may partly be noise of the view) at most WEAK_STEPS. */
const MIN_STEP_GAIN = 1.2;
const WEAK_STEPS = 2;
/** Raising needs the frame rate above target x the step's gain x this. */
const RAISE_MARGIN = 1.1;
/** A change of the frame rate by more than this factor without a change of the quality counts as
 *  a change of the load (ends the "no gain" verdicts). */
const LOAD_CHANGE = 1.2;

export const DEFAULT_ADAPTIVE: AdaptiveOptions = {
  targetFps: TARGET_FPS,
  minFps: MIN_FPS,
  raiseFps: RAISE_FPS,
  meanTolerance: 1,
  stepCost: RATIO_STEP ** 2,
  gainMin: 1.1,
  windowSeconds: 0.5,
  windowFrames: 3,
  outlierFactor: 4,
  maxOutliers: 1,
  outlierSeconds: 5,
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
  /** Axes whose step brought less than gainMin: left alone until the load changes for good (the
   *  bottleneck may change: a warm device, energy saving), but at least until the given time
   *  (lockSeconds, doubling with every verdict on the axis), so changing views cannot make the
   *  rule try a useless axis again and again. */
  private noGain: Record<Axis, number | null> = { ratio: null, budget: null };
  private verdicts: Record<Axis, number> = { ratio: 0, budget: 0 };
  /** First full mean on the current state: if the mean of the last raiseWindows windows moves away
   *  from it by more than LOAD_CHANGE without a change of the state, the load has changed. */
  private reference: number | null = null;
  /** Measured gain per step of an axis (fps factor), once it has shown to help. */
  private gain: Record<Axis, number | null> = { ratio: null, budget: null };
  /** Last step down and the frame rate measured just before it, until its gain is measured. */
  private pending: { axis: Axis; fps: number; count: number } | null = null;
  private now = 0;
  /** Time of the last frame left out as an outlier. */
  private lastOutlier = -Infinity;
  private window: number[] = [];
  private windowTime = 0;
  private results: WindowResult[] = [];
  private settle = 0;
  private stillFor = 0;
  private _changes = 0;
  /** State on probation after a raise (and the axis raised), the windows measured on it since;
   *  until when (and how often) each state is locked. */
  private probation: { state: string; axis: Axis; windows: number } | null = null;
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

  /** Whether lowering the pixel ratio and the budget may help (false: no gain lately). */
  get bottleneck(): Readonly<Record<Axis, boolean>> {
    return { ratio: this.helps("ratio"), budget: this.helps("budget") };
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
      // e.g. a resting finger, keep the running measurement); the view has changed, so the gain
      // of a pending step can no longer be measured fairly: take it back rather than keep a step
      // that may cost detail for nothing
      if (this.pending) {
        this.step[this.pending.axis] -= this.pending.count;
        this.taken.splice(-this.pending.count);
        this.pending = null;
        this._changes++;
      }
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
    const allowed = this.now - this.lastOutlier >= o.outlierSeconds ? o.maxOutliers : 0;
    const result = robustWindow(this.window, o.outlierFactor, allowed);
    if (result.frames < this.window.length) this.lastOutlier = this.now;
    this.results.push(result);
    if (this.results.length > Math.max(o.meanWindows, o.raiseWindows)) this.results.shift();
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
    const lasting = last(o.raiseWindows);
    if (recent.length > 0 && !this.pending) {
      if (this.reference === null) this.reference = mean;
      else if (lasting.length > 0 && Math.abs(Math.log(fpsOf(sum(lasting)) / this.reference)) > Math.log(LOAD_CHANGE)) {
        // the load has changed for good: expired verdicts end, and the windows (partly of the old
        // load) are no reference for a decision, so measure afresh first
        let ended = false;
        for (const axis of ["ratio", "budget"] as const) {
          const until = this.noGain[axis];
          if (until !== null && until <= this.now) {
            this.noGain[axis] = null;
            ended = true;
          }
        }
        // the reference stays while a verdict is still running, so the change still counts when
        // the verdict has run out
        if (ended) {
          this.reference = null;
          this.results = [];
          return;
        }
      }
    }
    if (this.pending) {
      // gain of the last step down: as long as the measurement before it (meanWindows windows
      // each, next to each other in time); until then nothing else is decided
      if (recent.length === 0) return;
      const { axis, fps, count } = this.pending;
      this.pending = null;
      const gain = mean / fps;
      if (gain < o.gainMin) {
        // no gain: take the step back (it costs detail for nothing), leave the axis alone for a
        // while, and try the other axis at once from the state measured before (fps)
        this.noGain[axis] = this.now + o.lockSeconds * 2 ** this.verdicts[axis]++;
        this.step[axis] -= count;
        this.taken.splice(-count);
        const next = this.axisDown();
        if (next !== null) this.lowerAlong(next, 1, fps);
        else this.changed();
        return;
      }
      this.gain[axis] = gain ** (1 / count);
    }
    const lower = (below.length > 0 && below.every((w) => fpsOf(w) < o.minFps)) || mean < o.targetFps * o.meanTolerance;
    // probation counts only windows in which both checks could run (enough history)
    if (this.probation && !lower && r.length >= o.meanWindows && ++this.probation.windows >= o.probeWindows) {
      this.probation = null;
    }
    if (lower) {
      const fps = Math.min(mean, ...below.map(fpsOf));
      const failed = this.lockIfProbe();
      if (failed !== null) {
        // the raise just failed: back along the same axis, its gain is known
        this.step[failed]++;
        this.taken.push(failed);
        this.changed();
        return;
      }
      const axis = this.axisDown();
      if (axis === null) return;
      // far too slow: several steps at once on an axis that has helped
      const perStep = this.gain[axis];
      const need = perStep === null ? 1 : Math.ceil(Math.log(o.targetFps / fps) / Math.log(Math.max(perStep, 1.01)));
      const steps = Math.max(1, perStep !== null && perStep < MIN_STEP_GAIN ? Math.min(need, WEAK_STEPS) : need);
      // reference for the gain: the windows that triggered the lowering (older ones may stem from
      // another load, e.g. before the device got warm)
      const trigger = below.length > 0 && below.every((w) => fpsOf(w) < o.minFps) ? sum(below) : sum(recent);
      this.lowerAlong(axis, steps, fpsOf(trigger));
      return;
    }
    const above = last(o.raiseWindows);
    const axis = this.taken[this.taken.length - 1];
    // hysteresis: undoing a step costs its measured gain, the frame rate must stay above the
    // target after it
    const raiseAt = axis ? Math.max(o.raiseFps, o.targetFps * (this.gain[axis] ?? 1) * RAISE_MARGIN) : Infinity;
    if (axis && above.length > 0 && above.every((w) => fpsOf(w) > raiseAt)) {
      this.step[axis]--;
      const state = this.state();
      if ((this.lockedUntil.get(state) ?? -Infinity) > this.now) {
        this.step[axis]++;
        return;
      }
      this.taken.pop();
      this.changed();
      this.probation = { state, axis, windows: 0 };
    }
  }

  /** Lowers `axis` by up to `steps` and waits for the gain against `fps` (measured before). */
  private lowerAlong(axis: Axis, steps: number, fps: number): void {
    const count = Math.min(steps, this.room(axis));
    this.pending = { axis, fps, count };
    this.step[axis] += count;
    for (let i = 0; i < count; i++) this.taken.push(axis);
    this.changed();
  }

  private helps(axis: Axis): boolean {
    return this.noGain[axis] === null;
  }

  /** Steps left on an axis. */
  private room(axis: Axis): number {
    const steps = axis === "ratio" ? this.axes.ratios.length : this.axes.budgets.length;
    return steps - 1 - this.step[axis];
  }

  /** Axis for the next step down: the pixel ratio first, not one that did not help; failing that,
   *  one whose verdict has run out (another try); null at the bottom or when neither may help
   *  (lowering would cost detail for nothing). */
  private axisDown(): Axis | null {
    const axes = (["ratio", "budget"] as const).filter((a) => this.room(a) > 0);
    const helping = axes.find((a) => this.helps(a));
    if (helping) return helping;
    const expired = axes.find((a) => (this.noGain[a] as number) <= this.now);
    if (expired === undefined) return null;
    this.noGain[expired] = null;
    return expired;
  }

  private state(): string {
    return `${this.step.ratio},${this.step.budget}`;
  }

  /** Leaving a state on probation: lock it (doubling on repeats); returns the axis raised into it,
   *  null if the current state is not on probation. */
  private lockIfProbe(): Axis | null {
    const probe = this.probation;
    this.probation = null;
    if (probe?.state !== this.state()) return null;
    const n = (this.locks.get(probe.state) ?? 0) + 1;
    this.locks.set(probe.state, n);
    this.lockedUntil.set(probe.state, this.now + this.options.lockSeconds * 2 ** (n - 1));
    return probe.axis;
  }

  private changed(): void {
    this._changes++;
    this.reference = null;
    this.restart();
  }

  private restart(): void {
    this.window = [];
    this.windowTime = 0;
    this.results = [];
    this.settle = this.options.settleSeconds;
  }
}
