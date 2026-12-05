// SPDX-License-Identifier: AGPL-3.0-or-later
// Installable PWA (KAN-54, US-039): service worker registration and cache policy, pairing UI.
import { describe, expect, it, vi } from "vitest";
import { expiryText, pairingAvailable, registerServiceWorker, svgImageSource } from "../src/pwa";
import { SHELL, cacheKey, cacheName, cacheable } from "../src/sw-policy";

const ORIGIN = "https://192.168.50.7:8765";

function host(isSecureContext: boolean, withWorker = true) {
  const register = vi.fn(() => Promise.resolve());
  return { register, host: { isSecureContext, navigator: withWorker ? { serviceWorker: { register } } : {} } };
}

describe("registerServiceWorker", () => {
  it("registers ./sw.js with scope ./ in a secure context of a production build", () => {
    /** Given HTTPS (or localhost), When the page starts, Then the worker next to the page is registered. */
    const { register, host: h } = host(true);
    expect(registerServiceWorker(h, true)).toBe(true);
    expect(register).toHaveBeenCalledWith("./sw.js", { scope: "./" });
  });

  it("does nothing over plain HTTP, without support or in the dev server", () => {
    /** Given an insecure context / no serviceWorker / dev mode, When the page starts, Then nothing is registered. */
    for (const [secure, worker, prod] of [[false, true, true], [true, false, true], [true, true, false]] as const) {
      const { register, host: h } = host(secure, worker);
      expect(registerServiceWorker(h, prod)).toBe(false);
      expect(register).not.toHaveBeenCalled();
    }
  });
});

describe("cacheable", () => {
  it("caches the app shell of the own origin", () => {
    /** Given pages, scripts and icons of this origin, When fetched with GET, Then they may be cached. */
    for (const path of ["/", "/scans.html", "/assets/main-abc.js", "/icon-192.png", "/manifest.webmanifest"]) {
      expect(cacheable("GET", new URL(path, ORIGIN), ORIGIN)).toBe(true);
    }
  });

  it("never caches API answers, scenes, the pairing URL, the CA or foreign origins", () => {
    /** Given private or token-bearing URLs, When fetched, Then the service worker leaves them alone (ADR-0013). */
    const never = [
      "/api/scans",
      "/api/scans/kueche/results/compress/files/scene.spz",
      "/scan/compress/scene.spz",
      "/pair?t=secret",
      "/ca.crt",
      "/export/scene.ply",
    ];
    for (const path of never) expect(cacheable("GET", new URL(path, ORIGIN), ORIGIN), path).toBe(false);
    expect(cacheable("GET", new URL("https://cdn.example/x.js"), ORIGIN)).toBe(false);
    expect(cacheable("POST", new URL("/scans.html", ORIGIN), ORIGIN)).toBe(false);
  });

  it("stores pages without their query (scan ids may be names)", () => {
    /** Given ?scan=<id> or ?scene=..., When the page is cached, Then the key holds origin and path only. */
    expect(cacheKey(new URL("/upload.html?scan=familie-mueller", ORIGIN))).toBe(`${ORIGIN}/upload.html`);
    expect(cacheKey(new URL("/?scene=/api/scans/x/results/compress/files/scene.spz", ORIGIN))).toBe(`${ORIGIN}/`);
  });

  it("names the cache per build and precaches only shell pages", () => {
    expect(cacheName("0.1.0", "abc1234")).toBe("drone-scan-shell-0.1.0-abc1234");
    expect(cacheName("0.1.0", null)).toBe("drone-scan-shell-0.1.0-dev");
    for (const path of SHELL) expect(cacheable("GET", new URL(path, `${ORIGIN}/`), ORIGIN)).toBe(true);
  });
});

describe("pairing UI", () => {
  it("is offered only on loopback while the server runs with --lan", () => {
    /** Given /api/health and the page's host name, When deciding, Then only the laptop itself sees the QR code. */
    expect(pairingAvailable({ lan: true }, "127.0.0.1")).toBe(true);
    expect(pairingAvailable({ lan: true }, "localhost")).toBe(true);
    expect(pairingAvailable({ lan: true }, "[::1]")).toBe(true);
    expect(pairingAvailable({ lan: true }, "192.168.50.7")).toBe(false);
    expect(pairingAvailable({ lan: false }, "127.0.0.1")).toBe(false);
    expect(pairingAvailable({}, "127.0.0.1")).toBe(false);
  });

  it("shows the server SVG as an image and the expiry in German", () => {
    expect(svgImageSource('<svg a="1"/>')).toBe("data:image/svg+xml;charset=utf-8,%3Csvg%20a%3D%221%22%2F%3E");
    expect(expiryText("2026-12-05T14:05:00+01:00")).toMatch(/^Einmalig gültig bis \d{2}:\d{2} Uhr\.$/);
  });
});
