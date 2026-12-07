// SPDX-License-Identifier: AGPL-3.0-or-later
// What the service worker (src/sw.ts, KAN-54) may cache: only the app shell of this origin.
// API answers, scenes and the pairing/CA paths never go into the cache: scans show private
// flats, and /pair carries the one-time token (ADR-0013).

export const CACHE_PREFIX = "drone-scan-shell-";

/** Pages and files cached on install so the installed app starts without the server. */
export const SHELL = ["./", "./index.html", "./upload.html", "./scans.html", "./process.html", "./guide.html", "./manifest.webmanifest", "./icon.svg"];

const PRIVATE_PATHS = /\/(api|scan)\/|\/pair$|\/ca\.crt$|\.(spz|ply)$/;

/** True if a GET of ``url`` from a page of ``origin`` may be served from or stored in the cache. */
export function cacheable(method: string, url: URL, origin: string): boolean {
  return method === "GET" && url.origin === origin && !PRIVATE_PATHS.test(url.pathname);
}

/** Cache name of a build (old caches with the prefix are removed on activation). */
export function cacheName(version: string, commit: string | null): string {
  return `${CACHE_PREFIX}${version}-${commit ?? "dev"}`;
}

/** Cache key of a URL: origin and path only, never the query (scan ids may be names). */
export function cacheKey(url: URL): string {
  return `${url.origin}${url.pathname}`;
}
