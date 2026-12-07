// SPDX-License-Identifier: AGPL-3.0-or-later
// URL parameters of the viewer (KAN-43). Without `scene` the viewer tries the scan layout next to
// the page (`scan/compress/scene.spz`, served by `make viewer-dev SCAN=...` or a static bundle).
// Only same-origin addresses are accepted: the viewer never loads from other hosts (offline rule).

export type Mode = "orbit" | "walk";
/** `auto`: adaptive resolution and splat budget on phones (KAN-87); `max`: full resolution
 *  (pixel ratio up to 2) and all splats, as before KAN-87 (baseline for comparisons). */
export type RenderQuality = "auto" | "max";

export interface ViewerParams {
  readonly scene: string;
  /** `ingest/manifest.json` with the quality report; missing file = no ampel. */
  readonly quality: string;
  /** true if the scene URL was given explicitly (a missing default scene is not an error). */
  readonly sceneGiven: boolean;
  readonly mode: Mode;
  /** fps overlay for measurements (Q-7). */
  readonly stats: boolean;
  /** true if `scene` or `quality` pointed to another host and was ignored. */
  readonly foreignUrl: boolean;
  /** Date of an older model (KAN-91, `asof`, ISO time) and the scan state that explains why;
   *  null for the current model. */
  readonly asOf: string | null;
  readonly state: string;
  /** The model is a quick preview (KAN-100, `preview=1`). */
  readonly preview: boolean;
  readonly render: RenderQuality;
  /** `render=` value that is neither `auto` nor `max` (shortened; the viewer uses `auto`), so a
   *  typo shows in the measurement report (KAN-95); null if absent or valid. */
  readonly renderUnknown: string | null;
  /** Splat budget (Spark LoD) overriding the default; null = default of the render quality. */
  readonly budget: number | null;
  /** Fixed pixel ratio overriding the adaptive one; null = default. */
  readonly dpr: number | null;
  /** Fixed camera flight with an fps report (Q-7 measurement, KAN-87). */
  readonly bench: boolean;
  /** Target frame rate of the adaptive quality (KAN-95); null = 30 fps. */
  readonly target: number | null;
}

export const BUDGET_RANGE = [10_000, 10_000_000] as const;
export const DPR_RANGE = [0.5, 3] as const;
export const TARGET_RANGE = [0.1, 120] as const;

function flagOn(value: string | null): boolean {
  return value !== null && value !== "0" && value !== "false";
}

/** Number from the URL clamped to [lo, hi]; null if missing or not a number. */
function clampedNumber(value: string | null, [lo, hi]: readonly [number, number]): number | null {
  if (value === null || value.trim() === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : null;
}

/** `url` resolved against `base` if it stays on the same origin, otherwise null. */
export function sameOrigin(url: string, base: string): string | null {
  try {
    const resolved = new URL(url, base);
    return resolved.origin === new URL(base).origin ? url : null;
  } catch {
    return null;
  }
}

export const DEFAULT_SCENE = "scan/compress/scene.spz";
export const DEFAULT_QUALITY = "scan/ingest/manifest.json";

export function parseParams(search: string, base: string): ViewerParams {
  const q = new URLSearchParams(search);
  const rawScene = q.get("scene");
  const rawQuality = q.get("quality");
  const scene = rawScene ? sameOrigin(rawScene, base) : null;
  const quality = rawQuality ? sameOrigin(rawQuality, base) : null;
  const bench = flagOn(q.get("bench"));
  const budget = clampedNumber(q.get("budget"), BUDGET_RANGE);
  const asOf = q.get("asof");
  return {
    scene: scene ?? DEFAULT_SCENE,
    quality: quality ?? DEFAULT_QUALITY,
    sceneGiven: Boolean(scene),
    foreignUrl: (Boolean(rawScene) && !scene) || (Boolean(rawQuality) && !quality),
    mode: q.get("mode") === "walk" ? "walk" : "orbit",
    stats: flagOn(q.get("stats")) || bench,
    render: q.get("render") === "max" ? "max" : "auto",
    renderUnknown: ["auto", "max", null].includes(q.get("render")) ? null : (q.get("render") as string).slice(0, 20),
    budget: budget === null ? null : Math.round(budget),
    dpr: clampedNumber(q.get("dpr"), DPR_RANGE),
    bench,
    target: clampedNumber(q.get("target"), TARGET_RANGE),
    asOf: asOf && !Number.isNaN(Date.parse(asOf)) ? asOf : null,
    state: q.get("state") ?? "",
    preview: flagOn(q.get("preview")),
  };
}
