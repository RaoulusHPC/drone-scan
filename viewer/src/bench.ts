// SPDX-License-Identifier: AGPL-3.0-or-later
// Reproducible frame-rate measurement (Q-7, KAN-87, `?bench=1`): a fixed camera flight driven by
// time (not by frames), so every device sees the same views for the same duration. During the
// warm-up the camera already turns (sorting, LoD and the adaptive resolution settle, which needs
// movement); then the measured flight turns once around at the start spot, looks up and down
// and circles the room from outside (whole scene in view). The report holds numbers only.

import type { SceneFrame, Vec3 } from "./frame";

/** Warm-up before measuring, in s: long enough for the adaptive quality to settle (KAN-95: each
 *  step with its gain measurement takes about 2.5 s; the device models of adaptive.test.ts at
 *  17-20 fps need up to about 12 s). Not part of the numbers. */
export const BENCH_WARMUP = 12;
/** Phases of the flight, in s: turn around, look up/down, circle from outside. */
export const BENCH_TURN = 8;
export const BENCH_TILT = 4;
export const BENCH_CIRCLE = 8;
export const BENCH_SECONDS = BENCH_TURN + BENCH_TILT + BENCH_CIRCLE;
/** Largest pitch while looking up and down, in radians. */
const TILT = 0.6;
/** Circle: radius as a multiple of the half footprint diagonal, height above the eye in units. */
const CIRCLE_RADIUS = 1.2;
const CIRCLE_RISE = 0.5;
/** Frames longer than this count as hitches in the report, in ms (KAN-95). */
const HITCH_MS = 100;
/** Window of the minimum, in ms (as the fps overlay: one second). */
const MIN_WINDOW_MS = 1000;

export interface BenchPose {
  readonly position: Vec3;
  readonly lookAt: Vec3;
}

/** Camera pose of the flight at `t` seconds after the warm-up (clamped to the flight). */
export function benchPose(t: number, frame: SceneFrame): BenchPose {
  const time = Math.min(Math.max(t, 0), BENCH_SECONDS);
  const { position: p, yaw: startYaw } = frame.start;
  const look = (yaw: number, pitch: number): BenchPose => ({
    position: p,
    lookAt: {
      x: p.x - Math.sin(yaw) * Math.cos(pitch),
      y: p.y + Math.sin(pitch),
      z: p.z - Math.cos(yaw) * Math.cos(pitch),
    },
  });
  if (time < BENCH_TURN) return look(startYaw + (2 * Math.PI * time) / BENCH_TURN, 0);
  if (time < BENCH_TURN + BENCH_TILT) {
    return look(startYaw, TILT * Math.sin((2 * Math.PI * (time - BENCH_TURN)) / BENCH_TILT));
  }
  const { footprint: f, center: c, unit } = frame;
  const radius = CIRCLE_RADIUS * Math.max(Math.hypot(f.maxX - f.minX, f.maxZ - f.minZ) / 2, unit);
  const angle = (2 * Math.PI * (time - BENCH_TURN - BENCH_TILT)) / BENCH_CIRCLE;
  return {
    position: { x: c.x + radius * Math.sin(angle), y: c.y + CIRCLE_RISE * unit, z: c.z + radius * Math.cos(angle) },
    lookAt: c,
  };
}

/**
 * Warm-up pose `remaining` seconds before the measurement: one slow turn the other way round at
 * the start spot, ending exactly at the start pose of the flight (no jump).
 */
export function warmupPose(remaining: number, frame: SceneFrame): BenchPose {
  const r = Math.min(Math.max(remaining, 0), BENCH_WARMUP);
  const { position: p, yaw } = frame.start;
  const a = yaw + (2 * Math.PI * r) / BENCH_WARMUP;
  return { position: p, lookAt: { x: p.x - Math.sin(a), y: p.y, z: p.z - Math.cos(a) } };
}

export interface BenchSummary {
  /** Frames over the measured time. */
  readonly fps: number;
  /** Lowest average over consecutive windows of at least one second (a frame longer than one
   *  second is a window of its own); null if the flight was shorter than one second. */
  readonly min: number | null;
  /** 95th percentile of the frame times, in ms. */
  readonly p95Ms: number;
  readonly frames: number;
  /** Share of frames longer than HITCH_MS (KAN-95: hitches vs. steady load). */
  readonly hitchShare: number;
}

/** Summary of frame timestamps in ms (at least two). */
export function summarize(times: readonly number[]): BenchSummary {
  if (times.length < 2) throw new Error("at least two frames needed");
  let min: number | null = null;
  let windowStart = times[0] as number;
  let count = 0;
  for (const t of times.slice(1)) {
    count++;
    if (t - windowStart >= MIN_WINDOW_MS) {
      const fps = (count * 1000) / (t - windowStart);
      min = min === null ? fps : Math.min(min, fps);
      windowStart = t;
      count = 0;
    }
  }
  const first = times[0] as number;
  const last = times[times.length - 1] as number;
  const deltas = times.slice(1).map((t, i) => t - (times[i] as number)).sort((a, b) => a - b);
  const p95 = deltas[Math.min(deltas.length - 1, Math.ceil(0.95 * deltas.length) - 1)] as number;
  const hitchShare = deltas.filter((d) => d > HITCH_MS).length / deltas.length;
  return { fps: ((times.length - 1) * 1000) / (last - first), min, p95Ms: p95, frames: times.length - 1, hitchShare };
}

export type BenchState =
  | { readonly phase: "warmup"; readonly pose: BenchPose; readonly remaining: number }
  | { readonly phase: "running"; readonly pose: BenchPose; readonly remaining: number }
  | { readonly phase: "done"; readonly summary: BenchSummary };

/** One measurement run: call `frame(now)` once per rendered frame with the timestamp in ms. */
export class BenchRun {
  private start: number | null = null;
  private readonly times: number[] = [];
  private result: BenchSummary | null = null;

  constructor(private readonly scene: SceneFrame) {}

  /** True once the warm-up is over (until the report). */
  get measuring(): boolean {
    return this.times.length > 0 && this.result === null;
  }

  frame(now: number): BenchState {
    if (this.result) return { phase: "done", summary: this.result };
    if (this.start === null) this.start = now;
    const t = (now - this.start) / 1000 - BENCH_WARMUP;
    if (t < 0) return { phase: "warmup", pose: warmupPose(-t, this.scene), remaining: -t };
    this.times.push(now);
    if (t >= BENCH_SECONDS && this.times.length >= 2) {
      this.result = summarize(this.times);
      return { phase: "done", summary: this.result };
    }
    return { phase: "running", pose: benchPose(t, this.scene), remaining: Math.max(0, BENCH_SECONDS - t) };
  }
}

const de = (value: number, digits = 0): string =>
  value.toLocaleString("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits });

export interface BenchContext {
  readonly splats: number;
  /** Size of the scene file in bytes (KAN-95: compare models), null if unknown. */
  readonly fileBytes?: number | null;
  /** Lowest splat budget used during the flight, null = all splats throughout. */
  readonly budget: number | null;
  readonly render: string;
  /** Lowest and highest pixel ratio used during the flight. */
  readonly ratio: readonly [number, number];
  /** Lowest and highest quality level (KAN-95, 0 = full quality). */
  readonly levels: readonly [number, number];
  /** Axes of the adaptive quality whose step brought no gain (KAN-95), e.g. ["Pixel-Ratio"]. */
  readonly noEffect?: readonly string[];
  readonly version: string;
}

/** German report for the page (numbers only, the PO copies it from the phone). */
export function benchReport(s: BenchSummary, c: BenchContext): string {
  const ratio = c.ratio[0] === c.ratio[1] ? de(c.ratio[0], 2) : `${de(c.ratio[0], 2)}–${de(c.ratio[1], 2)}`;
  const levels = c.levels[0] === c.levels[1] ? `${c.levels[0]}` : `${c.levels[0]}–${c.levels[1]}`;
  return [
    `Messfahrt (${BENCH_SECONDS} s): fps ${de(s.fps, 1)} · min ${s.min === null ? "–" : de(s.min)} · p95 ${de(s.p95Ms)} ms · Hänger ${de(100 * s.hitchShare, 1)} %`,
    `Splats ${de(c.splats)}${c.fileBytes ? ` (${de(c.fileBytes / 1024 / 1024, 1)} MB)` : ""} · Budget ${c.budget === null ? "alle" : de(c.budget)} · Pixel-Ratio ${ratio} · Stufe ${levels}${c.noEffect?.length ? ` · ohne Wirkung: ${c.noEffect.join(", ")}` : ""}`,
    `render=${c.render} · ${c.version}`,
  ].join("\n");
}
