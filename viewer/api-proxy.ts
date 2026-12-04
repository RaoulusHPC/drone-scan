// SPDX-License-Identifier: AGPL-3.0-or-later
// Forward /api of the Vite dev/preview server to `drone-scan serve` (KAN-30): the upload page then
// talks to the API under its own origin. Loopback only on both ends: the API stays unreachable
// from the LAN until KAN-54 (HTTPS in the LAN), so the proxy refuses to run on a LAN-bound server.
import type { Plugin, ProxyOptions } from "vite";

/** True if a Vite `host` setting listens on this machine only (Vite's default is localhost). */
export function isLoopbackHost(host: string | boolean | undefined): boolean {
  if (host === undefined || host === false) return true;
  if (host === true) return false;
  const name = host.replace(/^\[|\]$/g, "").toLowerCase();
  return name === "localhost" || name === "::1" || /^127(\.\d{1,3}){3}$/.test(name);
}

/** Proxy table for `API` (e.g. http://127.0.0.1:8765), or undefined without `API`. */
export function apiProxy(api: string | undefined): Record<string, ProxyOptions> | undefined {
  if (!api) return undefined;
  let url: URL;
  try {
    url = new URL(api);
  } catch {
    throw new Error(`API=${api} ist keine Adresse. Abhilfe: API=http://127.0.0.1:8765 setzen.`);
  }
  if (!/^https?:$/.test(url.protocol) || !isLoopbackHost(url.hostname)) {
    throw new Error(`API=${api} liegt nicht auf diesem Rechner. Abhilfe: API=http://127.0.0.1:8765 setzen.`);
  }
  // changeOrigin stays off: the server checks that Host and Origin are loopback names
  return { "/api": { target: url.origin, changeOrigin: false, ws: false } };
}

/** Stops dev/preview with a proxy on a non-loopback host (e.g. --host or HOST=0.0.0.0). */
export function apiProxyGuard(api: string | undefined): Plugin {
  let isPreview = false;
  return {
    name: "drone-scan-api-proxy-guard",
    config(_, env) {
      isPreview = env.isPreview === true;
    },
    configResolved(config) {
      if (!api || config.command !== "serve") return;
      const host = isPreview ? config.preview.host : config.server.host;
      if (!isLoopbackHost(host)) {
        throw new Error(
          "Der API-Proxy (API=…) ist nur auf 127.0.0.1 erlaubt: die API ist bis KAN-54 nicht für " +
            "das LAN freigegeben. Abhilfe: ohne --host bzw. mit BIND=127.0.0.1 starten oder API weglassen.",
        );
      }
    },
  };
}
