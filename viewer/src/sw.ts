// SPDX-License-Identifier: AGPL-3.0-or-later
// Service worker of the PWA (KAN-54): network first for the app shell, cache as fallback, so the
// installed app opens even while the laptop is off. No CDN, no background sync, nothing private
// in the cache (src/sw-policy.ts). Built to dist/sw.js (vite.config.ts).

import { CACHE_PREFIX, SHELL, cacheKey, cacheName, cacheable } from "./sw-policy";

// Minimal service worker typings (the DOM lib of tsconfig has no WebWorker scope).
interface ExtendableEvent extends Event {
  waitUntil(promise: Promise<unknown>): void;
}
interface FetchEvent extends ExtendableEvent {
  readonly request: Request;
  respondWith(response: Promise<Response>): void;
}
interface WorkerScope {
  readonly location: Location;
  readonly clients: { claim(): Promise<void> };
  skipWaiting(): Promise<void>;
  addEventListener(type: "install" | "activate", listener: (event: ExtendableEvent) => void): void;
  addEventListener(type: "fetch", listener: (event: FetchEvent) => void): void;
}

const scope = self as unknown as WorkerScope;
const CACHE = cacheName(__BUILD_INFO__.version, __BUILD_INFO__.commit);

scope.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      // one missing page must not prevent the installation
      .then((cache) => Promise.allSettled(SHELL.map((path) => cache.add(path))))
      .then(() => scope.skipWaiting()),
  );
});

scope.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith(CACHE_PREFIX) && k !== CACHE).map((k) => caches.delete(k))))
      .then(() => scope.clients.claim()),
  );
});

async function networkFirst(request: Request): Promise<Response> {
  try {
    const response = await fetch(request);
    if (response.ok && response.type === "basic") {
      const copy = response.clone();
      // stored without the query: ?scan=<id> / ?scene=... may contain names (privacy)
      void caches.open(CACHE).then((cache) => cache.put(cacheKey(new URL(request.url)), copy));
    }
    return response;
  } catch (err) {
    const cached = await caches.match(cacheKey(new URL(request.url)), { ignoreSearch: true });
    if (cached) return cached;
    throw err;
  }
}

scope.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (!cacheable(event.request.method, url, scope.location.origin)) return; // browser default
  event.respondWith(networkFirst(event.request));
});
