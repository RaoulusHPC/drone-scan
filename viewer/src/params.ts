// SPDX-License-Identifier: AGPL-3.0-or-later
// URL parameters of the viewer (KAN-43). Without `scene` the viewer tries the scan layout next to
// the page (`scan/compress/scene.spz`, served by `make viewer-dev SCAN=...` or a static bundle).
// Only same-origin addresses are accepted: the viewer never loads from other hosts (offline rule).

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
  /** true if `scene` or `quality` pointed to another host and was ignored. */
  readonly foreignUrl: boolean;
  /** Date of an older model (KAN-91, `asof`, ISO time) and the scan state that explains why;
   *  null for the current model. */
  readonly asOf: string | null;
  readonly state: string;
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
  const flag = q.get("stats");
  const asOf = q.get("asof");
  return {
    scene: scene ?? DEFAULT_SCENE,
    quality: quality ?? DEFAULT_QUALITY,
    sceneGiven: Boolean(scene),
    foreignUrl: (Boolean(rawScene) && !scene) || (Boolean(rawQuality) && !quality),
    mode: q.get("mode") === "walk" ? "walk" : "orbit",
    stats: flag !== null && flag !== "0" && flag !== "false",
    asOf: asOf && !Number.isNaN(Date.parse(asOf)) ? asOf : null,
    state: q.get("state") ?? "",
  };
}
