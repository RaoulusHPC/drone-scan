// SPDX-License-Identifier: AGPL-3.0-or-later
// Render settings per device and URL (KAN-87). `render=auto` (default): adaptive pixel ratio and,
// on touch devices, a splat budget through Spark's level of detail (view-dependent: full detail
// near the camera, coarser far away). `render=max`: as before KAN-87 (pixel ratio up to 2, all
// splats), the baseline for before/after measurements. `budget` and `dpr` override for tests.

import { DPR_RANGE, type ViewerParams } from "./params";

/** Highest pixel ratio (phones report 3; splat cost grows with the pixel count). */
export const MAX_PIXEL_RATIO = 2;
/** Lowest pixel ratio of the adaptive resolution (below the CSS pixel the image gets blurry). */
export const MIN_PIXEL_RATIO = 1;
/** Splats rendered per frame on touch devices (Spark's own default for Android is 1 M). */
export const TOUCH_SPLAT_BUDGET = 350_000;
/** Smallest LoD splat in screen pixels (Spark default 1; up to 5 "often indistinguishable"). */
export const LOD_RENDER_SCALE = 2;

export interface RenderSettings {
  /** Build Spark's LoD tree and render at most `budget` splats per frame. */
  readonly lod: boolean;
  readonly budget: number | null;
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
    return { lod: false, budget: null, lodRenderScale: 1, pixelRatio: [ratio, ratio] };
  }
  const budget = params.budget ?? (device.touch ? TOUCH_SPLAT_BUDGET : null);
  return {
    lod: budget !== null,
    budget,
    lodRenderScale: LOD_RENDER_SCALE,
    pixelRatio: fixed !== null ? [fixed, fixed] : [Math.min(MIN_PIXEL_RATIO, top), top],
  };
}
