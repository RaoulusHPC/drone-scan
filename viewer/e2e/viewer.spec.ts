// SPDX-License-Identifier: AGPL-3.0-or-later
// Smoke tests of the built viewer against a synthetic room (no real recordings, CLAUDE.md rule 3).
import { expect, test } from "@playwright/test";
import { roomPositions } from "../tests/room";
import { encodeSpz } from "./spz";

const scene = encodeSpz(roomPositions(6000), (i) => [80 + (i % 120), 120, 200 - (i % 100)]);
const manifest = {
  stage: "ingest",
  metrics: { quality: { overall: "gelb", flights: { f01: "gelb" }, hints: ["Langsamer bewegen."] } },
};

test.beforeEach(async ({ page }) => {
  await page.route("**/scan/compress/scene.spz", (route) =>
    route.fulfill({ body: scene, contentType: "application/octet-stream" }),
  );
  await page.route("**/scan/ingest/manifest.json", (route) => route.fulfill({ json: manifest }));
});

test("loads the scene, shows the ampel and switches to the walk mode", async ({ page }) => {
  /** Given a scan next to the viewer, When the page opens, Then the scene, ampel and toolbar appear. */
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  await expect(page.locator("#quality summary")).toHaveText("Aufnahmequalität eingeschränkt");
  await expect(page.locator("#quality .hints li")).toHaveText(["Langsamer bewegen."]);
  await expect(page.locator("#loading")).toBeHidden();
  const splats = await page.evaluate(() => (window as unknown as { __viewer: { splats: number } }).__viewer.splats);
  expect(splats).toBeGreaterThan(1000);

  await page.locator("#mode-button").click();
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk");
  await expect(page.locator("#mode-button")).toHaveText("Orbit");
});

test("shows the fps overlay with ?stats=1", async ({ page }) => {
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  await expect(page.locator("#stats")).toContainText("Splats:");
});

test("offers the file picker when no scene exists", async ({ page }) => {
  await page.unroute("**/scan/compress/scene.spz");
  await page.route("**/scan/compress/scene.spz", (route) => route.fulfill({ status: 404 }));
  await page.goto("./");
  await expect(page.locator("#message-text")).toContainText("Keine Szene gefunden");
  await expect(page.locator("#file-picker")).toBeVisible();
  await expect(page.locator("#upload-link")).toHaveAttribute("href", "./upload.html");
  await expect(page.locator("#scans-link")).toHaveAttribute("href", "./scans.html");
});

test("explains a missing WebGL2 (AC 3)", async ({ page }) => {
  /** Given a browser without WebGL2, When the page opens, Then a German message with a remedy appears. */
  await page.addInitScript(() => {
    const original = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, id: string, ...rest: unknown[]) {
      if (id === "webgl2") return null;
      return (original as (...a: unknown[]) => unknown).call(this, id, ...rest);
    } as typeof original;
  });
  await page.goto("./");
  await expect(page.locator("#message-text")).toContainText("kein WebGL2");
  await expect(page.locator("#message-text")).toContainText("Abhilfe");
});

interface ViewerProbe {
  eyeHeight: number | null;
  floorY: number | null;
  position: () => [number, number, number];
}

test("walks with WASD at eye height (AC 1 + 2)", async ({ page, isMobile }) => {
  /** Given the walk mode, When W is held, Then the camera moves and stays at eye height above the floor. */
  test.skip(isMobile, "keyboard only on the desktop");
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const probe = () => page.evaluate(() => {
    const v = (window as unknown as { __viewer: ViewerProbe }).__viewer;
    return { eye: v.eyeHeight, floor: v.floorY, pos: v.position() };
  });
  const before = await probe();
  expect(before.eye).not.toBeNull();
  // orientation (AC 5): the room is written y-up with its floor at y = 0; Spark must not flip it
  expect(before.floor as number).toBeCloseTo(0, 1);
  await page.keyboard.down("KeyW");
  await page.waitForTimeout(600);
  await page.keyboard.up("KeyW");
  const after = await probe();
  const moved = Math.hypot(after.pos[0] - before.pos[0], after.pos[2] - before.pos[2]);
  expect(moved).toBeGreaterThan(0.05);
  expect(after.pos[1] - (after.floor as number)).toBeCloseTo(after.eye as number, 1);
});

test("moves with a two-finger drag on touch screens (AC 2)", async ({ page, isMobile }) => {
  /** Given the walk mode on a phone, When two fingers drag up, Then the walker moves. */
  test.skip(!isMobile, "touch only");
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const position = () => page.evaluate(() => (window as unknown as { __viewer: ViewerProbe }).__viewer.position());
  const before = await position();
  const cdp = await page.context().newCDPSession(page);
  const fingers = (y: number) => [
    { x: 150, y, id: 1 },
    { x: 250, y, id: 2 },
  ];
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: fingers(500) });
  for (let y = 490; y >= 300; y -= 10) {
    await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: fingers(y) });
  }
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  await page.waitForTimeout(100);
  const after = await position();
  expect(Math.hypot(after[0] - before[0], after[2] - before[2])).toBeGreaterThan(0.05);
});
