// SPDX-License-Identifier: AGPL-3.0-or-later
// Installable PWA (KAN-54, US-039) on the built bundle. The preview server runs on 127.0.0.1, a
// secure context like HTTPS, so the service worker registers as it does behind `serve --lan`.
import { type Page, expect, test } from "@playwright/test";

const QR = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>';

async function fakeApi(page: Page, lan: boolean): Promise<void> {
  await page.route("**/api/health", (route) => route.fulfill({ json: { status: "ok", version: "0.1.0", lan } }));
  await page.route("**/api/scans", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/lan/pairing", (route) =>
    route.fulfill({
      status: 201,
      json: { url: "https://192.168.50.7:8765/pair?t=test", expires: "2026-12-05T14:05:00+01:00", qr_svg: QR },
    }),
  );
}

test("manifest and service worker make the app installable; nothing private is cached (AC 1)", async ({ page }) => {
  /** Given the built PWA, When a page opens, Then the worker controls it, the manifest is complete and only the shell is cached. */
  await fakeApi(page, false);
  await page.goto("./scans.html");
  const scope = await page.evaluate(async () => (await navigator.serviceWorker.ready).scope);
  expect(new URL(scope).pathname).toBe("/");

  const manifest = (await (await page.request.get("./manifest.webmanifest")).json()) as {
    id: string;
    start_url: string;
    display: string;
    icons: { src: string; sizes: string; type: string }[];
  };
  expect(manifest.id).toBe("./");
  expect(manifest.start_url).toBe("./scans.html");
  expect(manifest.display).toBe("fullscreen");
  for (const size of ["192x192", "512x512"]) {
    const icon = manifest.icons.find((i) => i.sizes === size && i.type === "image/png");
    expect(icon, size).toBeDefined();
    expect((await page.request.get(`./${icon?.src ?? ""}`)).ok()).toBe(true);
  }

  await page.reload(); // now controlled by the worker
  await expect.poll(() => page.evaluate(() => navigator.serviceWorker.controller !== null)).toBe(true);
  await page.goto("./upload.html?scan=familie-mueller"); // query must not reach the cache
  const cached = await page.evaluate(async () => {
    const urls: string[] = [];
    for (const key of await caches.keys()) for (const r of await (await caches.open(key)).keys()) urls.push(r.url);
    return urls;
  });
  expect(cached.some((u) => u.endsWith("/scans.html"))).toBe(true);
  expect(cached.filter((u) => /\/api\/|\/pair|\.spz$|\?/.test(u))).toEqual([]);
  expect(cached.some((u) => u.endsWith("/upload.html"))).toBe(true);
});

test("the laptop shows a pairing QR code while the server runs with --lan (AC 2)", async ({ page }) => {
  /** Given /api/health with lan=true on 127.0.0.1, When the button is clicked, Then the QR code and its expiry appear. */
  await fakeApi(page, true);
  await page.goto("./scans.html");
  await expect(page.locator("#pairing")).toBeVisible();
  await page.locator("#pairing-button").click();
  await expect(page.locator("#pairing-qr")).toHaveAttribute("src", /^data:image\/svg\+xml/);
  await expect(page.locator("#pairing-expiry")).toHaveText(/^Einmalig gültig bis \d{2}:\d{2} Uhr\.$/);
});

test("without --lan there is no pairing section", async ({ page }) => {
  await fakeApi(page, false);
  await page.goto("./scans.html");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready");
  await expect(page.locator("#pairing")).toBeHidden();
});
