// SPDX-License-Identifier: AGPL-3.0-or-later
// Vite config of the viewer (KAN-43). `base: "./"` keeps the build relocatable, so `dist/` works
// as a static bundle next to a scan. With SCAN=<scan dir> the dev/preview server serves exactly the
// two files the viewer needs under /scan/ (`make viewer-serve` is reachable in the LAN: frames and
// other images of the flat must never be served).

import { createReadStream, existsSync, statSync } from "node:fs";
import { join } from "node:path";
import type { Connect, Plugin } from "vite";
import { defineConfig } from "vite";
import { apiProxy, apiProxyGuard } from "./api-proxy.ts";

const SCAN_FILES: Record<string, { path: string; type: string }> = {
  "/scan/compress/scene.spz": { path: join("compress", "scene.spz"), type: "application/octet-stream" },
  "/scan/ingest/manifest.json": { path: join("ingest", "manifest.json"), type: "application/json" },
};

function scanFiles(root: string | undefined): Plugin {
  const middleware: Connect.NextHandleFunction = (req, res, next) => {
    const url = (req.url ?? "").split("?")[0] ?? "";
    if (!root || !url.startsWith("/scan/")) return next();
    const entry = SCAN_FILES[url];
    const file = entry ? join(root, entry.path) : null;
    if (!entry || !file || !existsSync(file) || !statSync(file).isFile()) {
      res.statusCode = 404;
      res.end();
      return;
    }
    res.setHeader("Content-Type", entry.type);
    res.setHeader("Content-Length", statSync(file).size);
    res.setHeader("Cache-Control", "no-store");
    createReadStream(file).pipe(res);
  };
  return {
    name: "drone-scan-scan-files",
    configureServer: (server) => void server.middlewares.use(middleware),
    configurePreviewServer: (server) => void server.middlewares.use(middleware),
  };
}

const api = process.env["API"];
const proxy = apiProxy(api);

export default defineConfig({
  base: "./",
  plugins: [scanFiles(process.env["SCAN"]), apiProxyGuard(api)],
  // THIRD-PARTY-LICENSES.md: licence texts of all bundled npm packages (MIT/Apache notices). Spark's
  // inlined WASM crates are permissive too (license-auditor KAN-43) but not listed by Vite.
  // upload.html (KAN-30) is a second page of the same PWA
  build: {
    target: "es2022",
    chunkSizeWarningLimit: 4096,
    license: { fileName: "THIRD-PARTY-LICENSES.md" },
    rolldownOptions: { input: { main: "index.html", upload: "upload.html" } },
  },
  // With API=http://127.0.0.1:8765 /api goes to `drone-scan serve` (loopback only, api-proxy.ts)
  server: {
    host: process.env["HOST"] ?? "127.0.0.1",
    port: Number(process.env["PORT"] ?? 5173),
    strictPort: true,
    ...(proxy ? { proxy } : {}),
  },
  preview: {
    host: process.env["HOST"] ?? "127.0.0.1",
    port: Number(process.env["PORT"] ?? 4173),
    strictPort: true,
    ...(proxy ? { proxy } : {}),
  },
});
