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

/** Gesture tests: light rendering (no LoD build, pixel ratio 1), so software WebGL keeps up. */
const LIGHT = "&render=max&dpr=1";

/**
 * Waits for `count` browser frames (KAN-94). The viewer moves the camera once per frame, so tests
 * wait for frames, not for wall-clock time: with software WebGL under load a frame can take
 * longer than a fixed timeout, and OrbitControls damps per frame.
 */
async function waitFrames(page: import("@playwright/test").Page, count: number): Promise<void> {
  await page.evaluate(
    (n) =>
      new Promise<void>((resolve) => {
        let left = n;
        const tick = (): void => (--left > 0 ? void requestAnimationFrame(tick) : resolve());
        requestAnimationFrame(tick);
      }),
    count,
  );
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
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const probe = () => page.evaluate(() => {
    const v = (window as unknown as { __viewer: ViewerProbe }).__viewer;
    return { eye: v.eyeHeight, floor: v.floorY, pos: v.position() };
  });
  const before = await probe();
  expect(before.eye).not.toBeNull();
  // orientation (AC 5): the room is written y-up with its floor at y = 0; Spark must not flip it
  expect(before.floor as number).toBeCloseTo(0, 1);
  await page.keyboard.down("KeyW");
  await waitFrames(page, 10);
  await page.keyboard.up("KeyW");
  const after = await probe();
  const moved = Math.hypot(after.pos[0] - before.pos[0], after.pos[2] - before.pos[2]);
  expect(moved).toBeGreaterThan(0.05);
  expect(after.pos[1] - (after.floor as number)).toBeCloseTo(after.eye as number, 1);
});

/** Drags two fingers (100 px apart) from (150, 400) by (dx, dy) in 10 steps; returns the walk along view right and forward. */
async function twoFingerDrag(page: import("@playwright/test").Page, dx: number, dy: number) {
  await page.goto(`./?mode=walk&stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const pose = () =>
    page.evaluate(() => {
      const v = (window as unknown as { __viewer: ViewerProbe }).__viewer;
      return { pos: v.position(), dir: v.direction() };
    });
  const before = await pose();
  const cdp = await page.context().newCDPSession(page);
  const fingers = (i: number) => [
    { x: 150 + (dx * i) / 10, y: 400 + (dy * i) / 10, id: 1 },
    { x: 250 + (dx * i) / 10, y: 400 + (dy * i) / 10, id: 2 },
  ];
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: fingers(0) });
  for (let i = 1; i <= 10; i++) {
    await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: fingers(i) });
  }
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  await waitFrames(page, 60); // the smoothed walk glides out (KAN-86)
  const after = await pose();
  const [mx, mz] = [after.pos[0] - before.pos[0], after.pos[2] - before.pos[2]];
  const [fx, fz] = [before.dir[0], before.dir[2]];
  const norm = Math.hypot(fx, fz);
  // horizontal right axis = forward x up = (-fz, fx)
  return { right: (mx * -fz + mz * fx) / norm, forward: (mx * fx + mz * fz) / norm };
}

test("walks forward when two fingers pull the room down (AC 2, KAN-94)", async ({ page, isMobile }) => {
  /** Given the walk mode on a phone, When two fingers drag down, Then the walker moves forward. */
  test.skip(!isMobile, "touch only");
  test.slow(); // waits for frames, which software WebGL renders slowly
  const move = await twoFingerDrag(page, 0, 200);
  expect(move.forward).toBeGreaterThan(0.05);
  expect(Math.abs(move.right)).toBeLessThan(0.2 * move.forward);
});

for (const [dx, side] of [[-100, "right"], [100, "left"]] as const) {
  test(`walks ${side} when two fingers drag the room ${side === "right" ? "left" : "right"} (KAN-94 AC 1)`, async ({ page, isMobile }) => {
    /** Given the walk mode on a phone, When two fingers drag sideways, Then the walker moves the other way (the room follows the fingers). */
    test.skip(!isMobile, "touch only");
    test.slow(); // waits for frames, which software WebGL renders slowly
    const move = await twoFingerDrag(page, dx, 0);
    const sign = side === "right" ? 1 : -1;
    expect(sign * move.right).toBeGreaterThan(0.05);
    expect(Math.abs(move.forward)).toBeLessThan(0.2 * Math.abs(move.right));
  });
}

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
  test.slow(); // waits for frames, which software WebGL renders slowly
  await page.goto(`./?mode=walk&stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const width = page.viewportSize()!.width;
  const yaw = async () => {
    const { dir } = await probe(page);
    return Math.atan2(-dir[0], -dir[2]);
  };
  const before = await yaw();
  const swiped = await swipeLeft(page);
  await waitFrames(page, 60); // smoothing glide
  let turned = (await yaw()) - before;
  turned = Math.atan2(Math.sin(turned), Math.cos(turned)); // wrap to (-pi, pi]
  const perWidth = ((Math.abs(turned) * 180) / Math.PI) * (width / swiped);
  expect(perWidth).toBeGreaterThanOrEqual(90);
  expect(perWidth).toBeLessThanOrEqual(120);
});

test("resets the view with the button (KAN-86 AC 3)", async ({ page }) => {
  /** Given a moved camera, When "Ansicht zurücksetzen" is clicked, Then the start view is back. */
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const start = await probe(page);
  // walk away with W (synthetic key events also work in the touch emulation)
  await page.evaluate(() => window.dispatchEvent(new KeyboardEvent("keydown", { code: "KeyW" })));
  await waitFrames(page, 10);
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
  test.slow(); // waits for frames, which software WebGL renders slowly
  await page.goto(`./?stats=1${LIGHT}`);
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
  // OrbitControls damps per frame (factor 0.05): after 90 frames 99 % of the turn is applied
  await waitFrames(page, 90);
  expect(await perWidth()).toBeGreaterThanOrEqual(90);
  await waitFrames(page, 30);
  expect(await perWidth()).toBeLessThanOrEqual(120);
});

test("resets the orbit while it still glides (KAN-86 AC 3)", async ({ page, isMobile }) => {
  /** Given an orbit swipe that still glides, When "Ansicht zurücksetzen" is pressed, Then the start view is back and stays. */
  test.skip(!isMobile, "touch only");
  test.slow(); // waits for frames, which software WebGL renders slowly
  await page.goto(`./?stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const start = await probe(page);
  await swipeLeft(page);
  const offStart = async () => {
    const { pos } = await probe(page);
    return Math.hypot(pos[0] - start.pos[0], pos[1] - start.pos[1], pos[2] - start.pos[2]);
  };
  expect(await offStart()).toBeGreaterThan(0.01);
  await page.getByRole("button", { name: "Ansicht zurücksetzen" }).tap();
  // the click of a tap may arrive a few frames later: wait for the reset, not for a fixed time
  await expect.poll(offStart, { timeout: 30_000 }).toBeLessThan(1e-3);
  await waitFrames(page, 60); // the rest of the glide must not turn the view away again
  const reset = await probe(page);
  for (const i of [0, 1, 2]) expect(reset.pos[i]).toBeCloseTo(start.pos[i] as number, 3);
  for (const i of [0, 1, 2]) expect(reset.dir[i]).toBeCloseTo(start.dir[i] as number, 3);
});

interface RenderProbe {
  lod: boolean;
  budget: number | null;
  splats: number;
  pixelRatio: () => number;
  renderedSplats: () => number;
}

const renderProbe = (page: import("@playwright/test").Page) =>
  page.evaluate(() => {
    const v = (window as unknown as { __viewer: RenderProbe }).__viewer;
    return { lod: v.lod, budget: v.budget, splats: v.splats, ratio: v.pixelRatio(), rendered: v.renderedSplats() };
  });

test("limits the rendered splats with &budget= (KAN-87)", async ({ page, isMobile }) => {
  /** Given a splat budget far below the scene size, When the scene renders, Then Spark draws at most about that many splats. */
  test.skip(isMobile, "same logic on both; heavy with software WebGL");
  await page.goto("./?stats=1&budget=10000");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const r = await renderProbe(page);
  expect(r.lod).toBe(true);
  expect(r.budget).toBe(10_000);
  expect(r.splats).toBeGreaterThan(40_000);
  // Spark picks the LoD splats asynchronously after the first frames
  await expect.poll(async () => (await renderProbe(page)).rendered, { timeout: 20_000 }).toBeLessThan(r.splats / 2);
  expect((await renderProbe(page)).rendered).toBeGreaterThan(0);
});

test("renders as before KAN-87 with &render=max", async ({ page, isMobile }) => {
  /** Given render=max, When the scene renders, Then no LoD and the fixed pixel ratio min(devicePixelRatio, 2). */
  await page.goto("./?stats=1&render=max");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const dpr = await page.evaluate(() => window.devicePixelRatio);
  const r = await renderProbe(page);
  expect(r.lod).toBe(false);
  expect(r.ratio).toBe(Math.min(dpr, 2));
  expect(r.rendered).toBe(r.splats);
  if (isMobile) expect(dpr).toBeGreaterThan(2); // Pixel 7: the old cap of 2 applies
});

test("uses the splat budget on phones by default (KAN-87)", async ({ page, isMobile }) => {
  test.skip(!isMobile, "phones only");
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const r = await renderProbe(page);
  expect(r.lod).toBe(true);
  expect(r.budget).toBe(350_000);
});

test("runs the measurement flight and shows the numbers (KAN-87)", async ({ page, isMobile }) => {
  /** Given &bench=1, When the 20 s flight ends, Then the page shows fps, min and p95 as text and input works again. */
  test.skip(isMobile, "same logic on both; heavy with software WebGL");
  test.setTimeout(120_000);
  await page.goto("./?bench=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const report = page.locator("#bench");
  await expect(report).toBeVisible();
  await expect(report).toContainText("Messfahrt");
  await expect(report).toHaveAttribute("data-state", "done", { timeout: 90_000 });
  await expect(report).toContainText(/Messfahrt \(20 s\): fps [\d.,]+ · min [\d.,–]+ · p95 [\d.]+ ms/);
  await expect(report).toContainText("render=auto");
  const result = await page.evaluate(() => (window as unknown as { __bench: { frames: number; fps: number } }).__bench);
  expect(result.frames).toBeGreaterThan(10);
  expect(result.fps).toBeGreaterThan(0);
  // controls are unlocked again: the start view is back
  const { pos, start } = await probe(page);
  expect(pos[0]).toBeCloseTo(start.x, 3);
  expect(pos[2]).toBeCloseTo(start.z, 3);
});

test("resetting ends an orbit gesture in progress (KAN-86 AC 3)", async ({ page, isMobile }) => {
  /** Given a finger still dragging, When "Ansicht zurücksetzen" fires, Then later moves of that finger no longer turn the view. */
  test.skip(!isMobile, "touch only");
  test.slow(); // waits for frames, which software WebGL renders slowly
  await page.goto(`./?stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const start = await probe(page);
  const cdp = await page.context().newCDPSession(page);
  const touch = (type: "touchStart" | "touchMove" | "touchEnd", x: number) =>
    cdp.send("Input.dispatchTouchEvent", { type, touchPoints: type === "touchEnd" ? [] : [{ x, y: 400, id: 1 }] });
  await touch("touchStart", 300);
  for (let x = 290; x >= 200; x -= 10) await touch("touchMove", x);
  // reset while the finger is still down (as late touch events on a slow device)
  await page.evaluate(() => document.getElementById("reset-button")?.click());
  for (let x = 190; x >= 100; x -= 10) await touch("touchMove", x);
  await touch("touchEnd", 100);
  await waitFrames(page, 60);
  const after = await probe(page);
  for (const i of [0, 1, 2]) expect(after.pos[i]).toBeCloseTo(start.pos[i] as number, 3);
  for (const i of [0, 1, 2]) expect(after.dir[i]).toBeCloseTo(start.dir[i] as number, 3);
});
