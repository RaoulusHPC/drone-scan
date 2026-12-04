// SPDX-License-Identifier: AGPL-3.0-or-later
// WebGL2 check before the renderer is created (KAN-43); Spark needs WebGL2.

export interface CanvasLike {
  getContext(id: "webgl2"): unknown;
}

export function hasWebGL2(createCanvas: () => CanvasLike): boolean {
  try {
    return Boolean(createCanvas().getContext("webgl2"));
  } catch {
    return false;
  }
}
