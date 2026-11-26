// SPDX-License-Identifier: AGPL-3.0-or-later
// Vite config of the viewer (KAN-43). `base: "./"` keeps the build relocatable, so `dist/` works
// as a static bundle next to a scan. With SCAN=<scan dir> the dev/preview server serves that scan
// under /scan/ (read-only, only below the scan directory), see `make viewer-dev`.

import { createReadStream, existsSync, statSync } from "node:fs";
import { resolve, sep } from "node:path";
import type { Connect, Plugin } from "vite";
import { defineConfig } from "vite";

const TYPES: Record<string, string> = { ".json": "application/json", ".spz": "application/octet-stream" };

function scanFiles(root: string | undefined): Plugin {
  const middleware: Connect.NextHandleFunction = (req, res, next) => {
    let url: string;
    try {
      url = decodeURIComponent((req.url ?? "").split("?")[0] ?? "");
    } catch {
      return next();
    }
    if (!root || !url.startsWith("/scan/")) return next();
    const base = resolve(root);
    const file = resolve(base, `.${url.slice("/scan".length)}`);
    if (!file.startsWith(base + sep) || !existsSync(file) || !statSync(file).isFile()) {
      res.statusCode = 404;
      res.end();
      return;
    }
    const ext = file.slice(file.lastIndexOf("."));
    res.setHeader("Content-Type", TYPES[ext] ?? "application/octet-stream");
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

export default defineConfig({
  base: "./",
  plugins: [scanFiles(process.env["SCAN"])],
  build: { target: "es2022", chunkSizeWarningLimit: 4096 },
  server: { host: process.env["HOST"] ?? "127.0.0.1", port: Number(process.env["PORT"] ?? 5173), strictPort: true },
  preview: { host: process.env["HOST"] ?? "127.0.0.1", port: Number(process.env["PORT"] ?? 4173), strictPort: true },
});
