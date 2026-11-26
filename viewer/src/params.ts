// SPDX-License-Identifier: AGPL-3.0-or-later
// URL parameters of the viewer (KAN-43). Without `scene` the viewer tries the scan layout next to
// the page (`scan/compress/scene.spz`, served by `make viewer-dev SCAN=...` or a static bundle).

export type Mode = "orbit" | "walk";

export interface ViewerParams {
  readonly scene: string;
  /** `ingest/manifest.json` with the quality report; missing file = no ampel. */
  readonly quality: string;
  /** true if the scene URL was given explicitly (a missing default scene is not an error). */
  readonly sceneGiven: boolean;
  readonly mode: Mode;
  /** fps overlay for measurements (Q-7). */
  readonly stats: boolean;
}

export const DEFAULT_SCENE = "scan/compress/scene.spz";
export const DEFAULT_QUALITY = "scan/ingest/manifest.json";

export function parseParams(search: string): ViewerParams {
  const q = new URLSearchParams(search);
  const scene = q.get("scene");
  const flag = q.get("stats");
  return {
    scene: scene || DEFAULT_SCENE,
    quality: q.get("quality") || DEFAULT_QUALITY,
    sceneGiven: Boolean(scene),
    mode: q.get("mode") === "walk" ? "walk" : "orbit",
    stats: flag !== null && flag !== "0" && flag !== "false",
  };
}
