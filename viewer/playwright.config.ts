// SPDX-License-Identifier: AGPL-3.0-or-later
// Playwright smoke tests of the built viewer (KAN-43): `make viewer-e2e`; CI runs them in shards (KAN-104).
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  // distribute single tests, not whole files, over workers and CI shards (KAN-104)
  fullyParallel: true,
  timeout: 60_000,
  reporter: "list",
  use: { baseURL: "http://127.0.0.1:4174" },
  webServer: {
    command: "pnpm exec vite build && pnpm exec vite preview --port 4174 --strictPort --host 127.0.0.1",
    url: "http://127.0.0.1:4174",
    reuseExistingServer: false,
    timeout: 120_000,
  },
  projects: [
    {
      name: "chromium",
      // software WebGL2 (SwiftShader) in headless runs without a GPU
      use: { ...devices["Desktop Chrome"], launchOptions: { args: ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"] } },
    },
    {
      name: "mobile",
      use: { ...devices["Pixel 7"], launchOptions: { args: ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"] } },
    },
  ],
});
