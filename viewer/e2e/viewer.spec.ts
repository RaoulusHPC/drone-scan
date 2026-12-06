// SPDX-License-Identifier: AGPL-3.0-or-later
// Smoke tests of the built viewer against a synthetic room (no real recordings, CLAUDE.md rule 3).
import { expect, test } from "@playwright/test";
import { ROOM, rng, roomPositions } from "../tests/room";
import { encodeSpz } from "./spz";

/** The synthetic room plus 5 % floaters up to ±100 units around it (as in real scans, KAN-86). */
function sceneWithFloaters(): Float32Array {
  const room = roomPositions(6000);
  const r = rng(3);
  const floaters = Array.from({ length: 3 * Math.round(room.length / 3 / 20) }, () => (r() * 2 - 1) * 100);
  return Float32Array.from([...room, ...floaters]);
}

const scene = encodeSpz(sceneWithFloaters(), (i) => [80 + (i % 120), 120, 200 - (i % 100)]);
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

test("marks an older model with its date and the reason (KAN-91 AC 1)", async ({ page }) => {
  /** Given the link to the last model of a scan that is being recomputed, When it opens,
   *  Then the scene loads and the toolbar says "Stand vom …" and that a new model is computed. */
  await page.goto("./?asof=2026-12-04T20%3A40%3A00Z&state=running");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  await expect(page.locator("#model-asof")).toHaveText(/^Stand vom .*2026, \d\d:\d\d · Ein neues Modell wird berechnet\.$/);
});

test("shows no date for the current model", async ({ page }) => {
  await page.goto("./");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  await expect(page.locator("#model-asof")).toBeHidden();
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
  direction: () => [number, number, number];
  start: () => { position: { x: number; y: number; z: number } };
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

const probe = (page: import("@playwright/test").Page) =>
  page.evaluate(() => {
    const v = (window as unknown as { __viewer: ViewerProbe }).__viewer;
    return { pos: v.position(), dir: v.direction(), start: v.start().position };
  });

test("starts inside the room at eye height despite floaters (KAN-86 AC 1)", async ({ page }) => {
  /** Given a room with floaters far outside, When the scene opens, Then the camera stands inside the room and looks level. */
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const { pos, dir } = await probe(page);
  expect(pos[0]).toBeGreaterThan(0);
  expect(pos[0]).toBeLessThan(ROOM.width);
  expect(pos[2]).toBeGreaterThan(0);
  expect(pos[2]).toBeLessThan(ROOM.depth);
  expect(pos[1]).toBeGreaterThan(0.4 * ROOM.height);
  expect(pos[1]).toBeLessThan(0.8 * ROOM.height);
  expect(Math.abs(dir[1])).toBeLessThan(0.05);
});

test("turns 90-120 degrees per screen width when swiping in the walk mode (KAN-86 AC 2)", async ({ page, isMobile }) => {
  /** Given the walk mode on a phone, When one finger swipes across the screen, Then the view turns 90-120 degrees per screen width. */
  test.skip(!isMobile, "touch only");
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const width = page.viewportSize()!.width;
  const yaw = async () => {
    const { dir } = await probe(page);
    return Math.atan2(-dir[0], -dir[2]);
  };
  const before = await yaw();
  const swiped = await swipeLeft(page);
  await page.waitForTimeout(800); // smoothing glide
  let turned = (await yaw()) - before;
  turned = Math.atan2(Math.sin(turned), Math.cos(turned)); // wrap to (-pi, pi]
  const perWidth = ((Math.abs(turned) * 180) / Math.PI) * (width / swiped);
  expect(perWidth).toBeGreaterThanOrEqual(90);
  expect(perWidth).toBeLessThanOrEqual(120);
});

test("resets the view with the button (KAN-86 AC 3)", async ({ page }) => {
  /** Given a moved camera, When "Ansicht zurücksetzen" is clicked, Then the start view is back. */
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const start = await probe(page);
  // walk away with W (synthetic key events also work in the touch emulation)
  await page.evaluate(() => window.dispatchEvent(new KeyboardEvent("keydown", { code: "KeyW" })));
  await page.waitForTimeout(500);
  await page.evaluate(() => window.dispatchEvent(new KeyboardEvent("keyup", { code: "KeyW" })));
  const moved = await probe(page);
  expect(Math.hypot(moved.pos[0] - start.pos[0], moved.pos[2] - start.pos[2])).toBeGreaterThan(0.05);
  await page.getByRole("button", { name: "Ansicht zurücksetzen" }).click();
  const reset = await probe(page);
  for (const i of [0, 1, 2]) expect(reset.pos[i]).toBeCloseTo(start.pos[i] as number, 3);
  for (const i of [0, 1, 2]) expect(reset.dir[i]).toBeCloseTo(start.dir[i] as number, 3);
});

test("shows the fps overlay with the toolbar switch (KAN-86)", async ({ page }) => {
  /** Given no ?stats, When the "fps" switch is pressed, Then the overlay appears; pressed again, it hides. */
  await page.goto("./");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const toggle = page.locator("#stats-button");
  await expect(page.locator("#stats")).toBeHidden();
  await expect(toggle).toHaveAttribute("aria-pressed", "false");
  await toggle.click();
  await expect(page.locator("#stats")).toBeVisible();
  await expect(page.locator("#stats")).toContainText("fps:");
  await expect(toggle).toHaveAttribute("aria-pressed", "true");
  await toggle.click();
  await expect(page.locator("#stats")).toBeHidden();
});

/** One-finger swipe from 80 % to 30 % of the width; returns the swiped distance in px. */
async function swipeLeft(page: import("@playwright/test").Page): Promise<number> {
  const width = page.viewportSize()!.width;
  const cdp = await page.context().newCDPSession(page);
  const [x0, x1, y] = [Math.round(width * 0.8), Math.round(width * 0.3), 400];
  let last = x0;
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: x0, y, id: 1 }] });
  for (let x = x0 - 10; x >= x1; x -= 10) {
    last = x;
    await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y, id: 1 }] });
  }
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  return x0 - last;
}

test("turns the orbit 90-120 degrees per screen width on touch (KAN-86 AC 2)", async ({ page, isMobile }) => {
  /** Given the orbit mode on a phone, When one finger swipes across the screen, Then the view turns 90-120 degrees per screen width. */
  test.skip(!isMobile, "touch only");
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const yaw = async () => {
    const { dir } = await probe(page);
    return Math.atan2(-dir[0], -dir[2]);
  };
  const before = await yaw();
  const swiped = await swipeLeft(page);
  const perWidth = async () => {
    let turned = (await yaw()) - before;
    turned = Math.atan2(Math.sin(turned), Math.cos(turned));
    return ((Math.abs(turned) * 180) / Math.PI) * (page.viewportSize()!.width / swiped);
  };
  // OrbitControls damps per frame; with software WebGL (few fps) the glide takes several seconds
  await expect.poll(perWidth, { timeout: 20_000 }).toBeGreaterThanOrEqual(90);
  await page.waitForTimeout(1000);
  expect(await perWidth()).toBeLessThanOrEqual(120);
});

test("resets the orbit while it still glides (KAN-86 AC 3)", async ({ page, isMobile }) => {
  /** Given an orbit swipe that still glides, When "Ansicht zurücksetzen" is pressed, Then the start view is back and stays. */
  test.skip(!isMobile, "touch only");
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const start = await probe(page);
  await swipeLeft(page);
  await page.getByRole("button", { name: "Ansicht zurücksetzen" }).tap();
  await page.waitForTimeout(500);
  const reset = await probe(page);
  for (const i of [0, 1, 2]) expect(reset.pos[i]).toBeCloseTo(start.pos[i] as number, 3);
  for (const i of [0, 1, 2]) expect(reset.dir[i]).toBeCloseTo(start.dir[i] as number, 3);
});
