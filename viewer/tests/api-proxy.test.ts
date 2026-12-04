// SPDX-License-Identifier: AGPL-3.0-or-later
// The /api proxy of the dev/preview server stays on loopback until KAN-54 (KAN-30).
import type { ResolvedConfig } from "vite";
import { describe, expect, it } from "vitest";
import { apiProxy, apiProxyGuard, isLoopbackHost } from "../api-proxy";

function resolve(plugin: ReturnType<typeof apiProxyGuard>, config: Partial<ResolvedConfig> & { isPreview?: boolean }): void {
  const configHook = plugin.config;
  const configFn = typeof configHook === "function" ? configHook : configHook?.handler;
  void configFn?.call({} as never, {}, { command: "serve", mode: "development", isPreview: config.isPreview ?? false });
  const hook = plugin.configResolved;
  const fn = typeof hook === "function" ? hook : hook?.handler;
  fn?.call({} as never, config as ResolvedConfig);
}

describe("API proxy (loopback only)", () => {
  it("accepts only loopback hosts", () => {
    for (const host of [undefined, false, "localhost", "127.0.0.1", "127.1.2.3", "::1", "[::1]"]) {
      expect(isLoopbackHost(host)).toBe(true);
    }
    for (const host of [true, "0.0.0.0", "::", "192.168.1.20", "drone.local", "127.0.0.1.nip.io"]) {
      expect(isLoopbackHost(host)).toBe(false);
    }
  });

  it("forwards /api to a loopback API and keeps the Host header", () => {
    expect(apiProxy(undefined)).toBeUndefined();
    expect(apiProxy("http://127.0.0.1:8765")).toEqual({
      "/api": { target: "http://127.0.0.1:8765", changeOrigin: false, ws: false },
    });
  });

  it("refuses an API outside this machine", () => {
    expect(() => apiProxy("http://192.168.1.20:8765")).toThrow(/Abhilfe/);
    expect(() => apiProxy("file:///etc/passwd")).toThrow(/Abhilfe/);
    expect(() => apiProxy("kein url")).toThrow(/Abhilfe/);
  });

  it("stops a dev or preview server bound to the LAN while the proxy is on", () => {
    /** Given API is set, When Vite resolves a non-loopback host, Then it refuses to start. */
    const guard = apiProxyGuard("http://127.0.0.1:8765");
    const lan = { command: "serve", isPreview: false, server: { host: "0.0.0.0" }, preview: { host: "127.0.0.1" } };
    expect(() => resolve(guard, lan as unknown as Partial<ResolvedConfig> & { isPreview?: boolean })).toThrow(/KAN-54/);
    const preview = { ...lan, isPreview: true, server: { host: "127.0.0.1" }, preview: { host: true } };
    expect(() => resolve(guard, preview as unknown as Partial<ResolvedConfig> & { isPreview?: boolean })).toThrow(/KAN-54/);
    const local = { ...lan, server: { host: "127.0.0.1" } };
    expect(() => resolve(guard, local as unknown as Partial<ResolvedConfig> & { isPreview?: boolean })).not.toThrow();
    expect(() => resolve(apiProxyGuard(undefined), lan as unknown as Partial<ResolvedConfig> & { isPreview?: boolean })).not.toThrow();
  });
});
