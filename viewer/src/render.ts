// SPDX-License-Identifier: AGPL-3.0-or-later
// Render settings per device and URL (KAN-87, KAN-95). `render=auto` (default): full quality at
// first; only if the frame rate misses the target, adaptive.ts lowers the pixel ratio and then, on
// touch devices, the splat budget through Spark's level of detail (view-dependent: full detail
// near the camera, coarser far away). `render=max`: as before KAN-87 (pixel ratio up to 2, all
// splats), the baseline for before/after measurements. `budget` and `dpr` override for tests.

import { type QualityLevel, RATIO_STEP } from "./adaptive";
import { DPR_RANGE, type ViewerParams } from "./params";

/** A last pixel ratio step closer than this factor to the lowest ratio merges into it. */
const MERGE_LAST = 1.05;

/** Highest pixel ratio (phones report 3; splat cost grows with the pixel count). */
export const MAX_PIXEL_RATIO = 2;
/** Lowest pixel ratio of the adaptive resolution (below the CSS pixel the image gets blurry). */
export const MIN_PIXEL_RATIO = 1;
/** Splat budgets the adaptive quality steps through on touch devices, after the pixel ratio
 *  (Spark's own default for Android is 1 M; 350 k was the fixed budget of KAN-87). */
export const TOUCH_SPLAT_BUDGETS = [1_000_000, 600_000, 350_000] as const;
/** Smallest LoD splat in screen pixels (Spark default 1; up to 5 "often indistinguishable"). */
export const LOD_RENDER_SCALE = 2;

export interface RenderSettings {
  /** Build Spark's LoD tree (needed for a fixed or an adaptive budget). */
  readonly lod: boolean;
  /** Fixed budget (`&budget=`): LoD always on; null = all splats unless the quality steps down. */
  readonly budget: number | null;
  /** Budgets the adaptive quality may step down to (empty: it adapts the pixel ratio only). */
  readonly budgets: readonly number[];
  readonly lodRenderScale: number;
  /** Pixel ratio range; min === max means a fixed ratio (no adaptation). */
  readonly pixelRatio: readonly [number, number];
}

export function renderSettings(
  params: Pick<ViewerParams, "render" | "budget" | "dpr">,
  device: { readonly touch: boolean; readonly devicePixelRatio: number },
): RenderSettings {
  const top = Math.min(Math.max(device.devicePixelRatio, DPR_RANGE[0]), MAX_PIXEL_RATIO);
  const fixed = params.dpr;
  if (params.render === "max") {
    const ratio = fixed ?? top;
    return { lod: false, budget: null, budgets: [], lodRenderScale: 1, pixelRatio: [ratio, ratio] };
  }
  const budgets = params.budget === null && device.touch ? TOUCH_SPLAT_BUDGETS : [];
  return {
    lod: params.budget !== null || budgets.length > 0,
    budget: params.budget,
    budgets,
    lodRenderScale: LOD_RENDER_SCALE,
    pixelRatio: fixed !== null ? [fixed, fixed] : [Math.min(MIN_PIXEL_RATIO, top), top],
  };
}

/**
 * Quality ladder for a scene of `splats` splats, best first: the pixel ratio from the highest
 * down to the lowest in steps of RATIO_STEP (a last step of under 5 % merges into the lowest),
 * then (at the lowest ratio) the budgets below the
 * scene size. A scene smaller than every budget still gets the smallest one: LoD then only
 * drops splats below LOD_RENDER_SCALE pixels.
 */
export function qualityLevels(settings: RenderSettings, splats: number): QualityLevel[] {
  const [lo, hi] = settings.pixelRatio;
  const ratios = [hi];
  for (let r = hi * RATIO_STEP; ratios[ratios.length - 1] as number > lo; r *= RATIO_STEP) ratios.push(r < lo * MERGE_LAST ? lo : r);
  const levels: QualityLevel[] = ratios.map((ratio) => ({ ratio, budget: settings.budget }));
  if (settings.budgets.length > 0) {
    const below = settings.budgets.filter((b) => b < splats);
    const budgets = below.length > 0 ? below : settings.budgets.slice(-1);
    for (const budget of budgets) levels.push({ ratio: lo, budget });
  }
  return levels;
}
