// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { BENCH_SECONDS, BENCH_WARMUP, BenchRun, benchPose, benchReport, summarize, warmupPose } from "../src/bench";
import { FloorMap } from "../src/floor";
import { computeFrame } from "../src/frame";
import { ROOM, roomPositions } from "./room";

const positions = roomPositions(5000);
const frame = computeFrame(positions, FloorMap.fromPositions(positions));

describe("bench flight (KAN-87)", () => {
  it("lasts 20 s and starts at the start view", () => {
    /** Given the scene frame, When the flight starts, Then the camera is at the start pose looking along the start yaw. */
    expect(BENCH_SECONDS).toBe(20);
    const p = benchPose(0, frame);
    expect(p.position).toEqual(frame.start.position);
    const dx = p.lookAt.x - p.position.x;
    const dz = p.lookAt.z - p.position.z;
    const tx = frame.start.target.x - p.position.x;
    const tz = frame.start.target.z - p.position.z;
    expect((dx * tx + dz * tz) / Math.hypot(tx, tz)).toBeCloseTo(1, 6); // same direction
  });

  it("moves during the warm-up and ends it at the start of the flight", () => {
    /** Given the warm-up, When time passes, Then the view turns (the adaptive resolution needs movement) and meets the flight's first pose. */
    const views = [5, 4, 3, 2, 1].map((r) => warmupPose(r, frame).lookAt);
    expect(new Set(views.map((v) => `${v.x.toFixed(3)},${v.z.toFixed(3)}`)).size).toBe(5);
    const end = warmupPose(0, frame);
    const first = benchPose(0, frame);
    expect(end.position).toEqual(first.position);
    expect(end.lookAt.x).toBeCloseTo(first.lookAt.x, 9);
    expect(end.lookAt.z).toBeCloseTo(first.lookAt.z, 9);
    expect(BENCH_WARMUP).toBeGreaterThanOrEqual(5);
  });

  it("is deterministic and depends on time only", () => {
    for (const t of [0, 3.3, 9, 14.2, 19.9]) expect(benchPose(t, frame)).toEqual(benchPose(t, frame));
    expect(benchPose(25, frame)).toEqual(benchPose(BENCH_SECONDS, frame));
  });

  it("stays inside the room for the turn and circles outside it at the end", () => {
    const inside = (p: { x: number; z: number }): boolean => p.x > 0 && p.x < ROOM.width && p.z > 0 && p.z < ROOM.depth;
    for (let t = 0; t < 12; t += 0.5) expect(inside(benchPose(t, frame).position)).toBe(true);
    for (let t = 12.5; t < 20; t += 0.5) {
      const p = benchPose(t, frame);
      expect(inside(p.position)).toBe(false);
      expect(p.lookAt).toEqual(frame.center);
    }
  });
});

describe("summarize", () => {
  it("computes mean fps, one-second minimum and p95", () => {
    /** Given 2 s at 60 fps and 2 s at 20 fps, When summarized, Then mean, min and p95 match. */
    const times: number[] = [];
    let t = 0;
    for (; t < 2000; t += 1000 / 60) times.push(t);
    for (; t <= 4000; t += 50) times.push(t);
    const s = summarize(times);
    expect(s.fps).toBeCloseTo(((times.length - 1) * 1000) / ((times.at(-1) as number) - (times[0] as number)), 9);
    expect(s.fps).toBeGreaterThan(20);
    expect(s.fps).toBeLessThan(60);
    expect(s.min).toBeCloseTo(20, 0);
    expect(s.p95Ms).toBeCloseTo(50, 6);
    expect(s.frames).toBe(times.length - 1);
    expect(s.hitchShare).toBe(0);
  });

  it("reports the share of hitches (KAN-95)", () => {
    /** Given 33 ms frames with a 200 ms hitch every tenth frame, When summarized, Then the hitch share is 10 %. */
    const times = [0];
    for (let i = 1; i <= 100; i++) times.push((times.at(-1) as number) + (i % 10 === 0 ? 200 : 33));
    expect(summarize(times).hitchShare).toBeCloseTo(0.1, 9);
  });

  it("never reports a minimum above the mean at very low frame rates", () => {
    /** Given frames 1.5 s apart (software rendering), When summarized, Then min is about 0.7 fps, not a spike. */
    const times = Array.from({ length: 15 }, (_, i) => i * 1500);
    const s = summarize(times);
    expect(s.min).toBeCloseTo(1000 / 1500, 6);
    expect(s.min as number).toBeLessThanOrEqual(s.fps + 1e-9);
  });
});

describe("BenchRun", () => {
  it("warms up, measures 20 s and reports once", () => {
    const run = new BenchRun(frame);
    expect(run.frame(0).phase).toBe("warmup");
    expect(run.measuring).toBe(false);
    const fps = 40;
    let state = run.frame(BENCH_WARMUP * 1000);
    expect(state.phase).toBe("running");
    expect(run.measuring).toBe(true);
    let now = BENCH_WARMUP * 1000;
    while (state.phase !== "done") {
      now += 1000 / fps;
      state = run.frame(now);
    }
    expect(now / 1000).toBeCloseTo(BENCH_WARMUP + BENCH_SECONDS, 1);
    expect(run.measuring).toBe(false); // KAN-95: the level range covers the measured flight only
    expect(state.summary.fps).toBeCloseTo(fps, 1);
    expect(run.frame(now + 1000)).toEqual(state); // finished: stays done
  });

  it("writes a German numbers-only report", () => {
    const text = benchReport(
      { fps: 31.25, min: 24.4, p95Ms: 41.2, frames: 625, hitchShare: 0.012 },
      { splats: 538_000, budget: 350_000, render: "auto", ratio: [1.2, 2], levels: [0, 6], version: "Version 0.1.0" },
    );
    expect(text).toContain("fps 31,3 · min 24 · p95 41 ms · Hänger 1,2 %");
    expect(text).toContain("Splats 538.000 · Budget 350.000 · Pixel-Ratio 1,20–2,00 · Stufe 0–6");
    const full = benchReport(
      { fps: 50, min: 37, p95Ms: 22, frames: 1000, hitchShare: 0 },
      { splats: 538_000, budget: null, render: "auto", ratio: [2, 2], levels: [0, 0], version: "Version 0.1.0" },
    );
    expect(full).toContain("Budget alle · Pixel-Ratio 2,00 · Stufe 0\n");
    const splatBound = benchReport(
      { fps: 32, min: 26, p95Ms: 40, frames: 640, hitchShare: 0 },
      { splats: 1_500_000, fileBytes: 23.4 * 1024 * 1024, budget: 600_000, render: "auto", ratio: [2, 2], levels: [0, 2], noEffect: ["Pixel-Ratio"], version: "Version 0.1.0" },
    );
    expect(splatBound).toContain("Splats 1.500.000 (23,4 MB) · Budget 600.000 · Pixel-Ratio 2,00 · Stufe 0–2 · ohne Wirkung: Pixel-Ratio");
    expect(text).toContain("render=auto");
  });
});
