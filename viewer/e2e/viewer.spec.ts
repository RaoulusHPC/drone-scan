// SPDX-License-Identifier: AGPL-3.0-or-later
// Smoke tests of the built viewer against a synthetic room (no real recordings, CLAUDE.md rule 3).
import { type Page, expect, test } from "@playwright/test";
import { ROOM, rng, roomPositions } from "../tests/room";
import { encodeSpz } from "./spz";

/** The synthetic room plus 5 % floaters up to ±100 units around it (as in real scans, KAN-86). */
function sceneWithFloaters(): Float32Array {
  const room = roomPositions(6000);
  const r = rng(3);
  const floaters = Array.from({ length: 3 * Math.round(room.length / 3 / 20) }, () => (r() * 2 - 1) * 100);
  return Float32Array.from([...room, ...floaters]);
}

/**
 * Waits until the page has rendered `count` more frames. Software WebGL under load renders only
 * a few frames per second, and the viewer applies keys, glides and late input once per frame:
 * the gesture tests therefore wait for frames or for a state, never for a fixed time.
 */
function frames(page: Page, count: number): Promise<void> {
  return page.evaluate(
    (n) =>
      new Promise<void>((resolve) => {
        const next = (left: number): void => {
          if (left <= 0) resolve();
          else requestAnimationFrame(() => next(left - 1));
        };
        next(n);
      }),
    count,
  );
}

/** Gesture tests: light rendering (no LoD build, pixel ratio 1), so software WebGL keeps up. */
const LIGHT = "&render=max&dpr=1";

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
  const moved = async () => {
    const { pos } = await probe();
    return Math.hypot(pos[0] - before.pos[0], pos[2] - before.pos[2]);
  };
  // held until it walked: W moves only in rendered frames
  await page.keyboard.down("KeyW");
  await expect.poll(moved, { timeout: 20_000 }).toBeGreaterThan(0.05);
  await page.keyboard.up("KeyW");
  const after = await probe();
  expect(after.pos[1] - (after.floor as number)).toBeCloseTo(after.eye as number, 1);
});

/**
 * Drags two fingers (100 px apart) from (150, 400) by (dx, dy) in 10 steps and returns the walk
 * along the view's right and forward axes once the smoothed movement has settled (KAN-94).
 */
async function twoFingerDrag(page: Page, dx: number, dy: number): Promise<{ right: number; forward: number }> {
  await page.goto(`./?mode=walk&stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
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
  const [fx, fz] = [before.dir[0], before.dir[2]];
  const norm = Math.hypot(fx, fz);
  const walked = async () => {
    const after = await pose();
    const [mx, mz] = [after.pos[0] - before.pos[0], after.pos[2] - before.pos[2]];
    // horizontal right axis = forward x up = (-fz, fx)
    return { right: (mx * -fz + mz * fx) / norm, forward: (mx * fx + mz * fz) / norm };
  };
  // the smoother releases the drag over the next frames: wait until it walked, then let it settle
  await expect.poll(async () => Math.hypot(...Object.values(await walked())), { timeout: 20_000 }).toBeGreaterThan(0.05);
  await frames(page, 30);
  return walked();
}

test("walks forward when two fingers pull the room down (AC 2, KAN-94)", async ({ page, isMobile }) => {
  /** Given the walk mode on a phone, When two fingers drag down, Then the walker moves forward. */
  test.skip(!isMobile, "touch only");
  test.slow(); // gestures with software WebGL: a few fps, more under load
  const move = await twoFingerDrag(page, 0, 200);
  expect(move.forward).toBeGreaterThan(0.05);
  expect(Math.abs(move.right)).toBeLessThan(0.2 * move.forward);
});

for (const [dx, side] of [[-100, "right"], [100, "left"]] as const) {
  test(`walks ${side} when two fingers drag the room ${side === "right" ? "left" : "right"} (KAN-94 AC 1)`, async ({ page, isMobile }) => {
    /** Given the walk mode on a phone, When two fingers drag sideways, Then the walker moves the other way (the room follows the fingers). */
    test.skip(!isMobile, "touch only");
    test.slow(); // gestures with software WebGL: a few fps, more under load
    const move = await twoFingerDrag(page, dx, 0);
    const sign = side === "right" ? 1 : -1;
    expect(sign * move.right).toBeGreaterThan(0.05);
    expect(Math.abs(move.forward)).toBeLessThan(0.2 * Math.abs(move.right));
  });
}

const probe = (page: Page) =>
  page.evaluate(() => {
    const v = (window as unknown as { __viewer: ViewerProbe }).__viewer;
    return { pos: v.position(), dir: v.direction(), start: v.start().position };
  });

type Pose = Awaited<ReturnType<typeof probe>>;

/** Largest difference of position and view direction between two poses. */
const poseDistance = (a: Pose, b: Pose): number =>
  Math.max(...[0, 1, 2].flatMap((i) => [Math.abs(a.pos[i]! - b.pos[i]!), Math.abs(a.dir[i]! - b.dir[i]!)]));

/**
 * The start view comes back and stays. Waits for it first: a tap becomes a click only after the
 * touch events (late on a slow device), then checks that later frames do not turn it away again.
 */
async function expectStartView(page: Page, start: Pose): Promise<void> {
  await expect.poll(async () => poseDistance(await probe(page), start), { timeout: 20_000 }).toBeLessThan(5e-4);
  await frames(page, 3);
  const pose = await probe(page);
  for (const i of [0, 1, 2]) expect(pose.pos[i]).toBeCloseTo(start.pos[i] as number, 3);
  for (const i of [0, 1, 2]) expect(pose.dir[i]).toBeCloseTo(start.dir[i] as number, 3);
}

/** Turn of the view since `before`, in degrees per screen width for a swipe of `swiped` px. */
async function degreesPerWidth(page: Page, before: Pose, swiped: number): Promise<number> {
  const yaw = (pose: Pose): number => Math.atan2(-pose.dir[0], -pose.dir[2]);
  let turned = yaw(await probe(page)) - yaw(before);
  turned = Math.atan2(Math.sin(turned), Math.cos(turned)); // wrap to (-pi, pi]
  return ((Math.abs(turned) * 180) / Math.PI) * (page.viewportSize()!.width / swiped);
}

/** The final turn of a swipe in degrees per screen width, once the glide has ended (no change over 3 frames). */
async function finalDegreesPerWidth(page: Page, before: Pose, swiped: number): Promise<number> {
  let last = Number.NaN;
  const settled = async (): Promise<boolean> => {
    await frames(page, 3);
    const now = await degreesPerWidth(page, before, swiped);
    const still = Math.abs(now - last) < 0.01;
    last = now;
    return still;
  };
  await expect.poll(settled, { timeout: 30_000 }).toBe(true);
  return last;
}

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
  test.slow(); // gestures with software WebGL: a few fps, more under load
  await page.goto(`./?mode=walk&stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const before = await probe(page);
  const swiped = await swipeLeft(page);
  // the smoother releases the swipe over the next frames
  const perWidth = await finalDegreesPerWidth(page, before, swiped);
  expect(perWidth).toBeGreaterThanOrEqual(90);
  expect(perWidth).toBeLessThanOrEqual(120);
});

/** One-finger swipe by (dx, dy) px from the screen centre in 8 steps (real touch events via CDP). */
async function swipe(page: Page, dx: number, dy: number): Promise<void> {
  const { width, height } = page.viewportSize()!;
  const cdp = await page.context().newCDPSession(page);
  const point = (i: number) => [{ x: Math.round(width / 2 + (dx * i) / 8), y: Math.round(height / 2 + (dy * i) / 8), id: 1 }];
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: point(0) });
  for (let i = 1; i <= 8; i++) await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: point(i) });
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
}

/**
 * Turn of the view since `before` in degrees once the glide has ended (no change over 3 frames):
 * `right` > 0 = turned right, `down` > 0 = looks further down.
 */
async function settledTurn(page: Page, before: Pose): Promise<{ right: number; down: number }> {
  const turn = async () => {
    const after = await probe(page);
    const yaw = (pose: Pose): number => Math.atan2(-pose.dir[0], -pose.dir[2]);
    const pitch = (pose: Pose): number => Math.asin(pose.dir[1]);
    const left = yaw(after) - yaw(before);
    const deg = (rad: number): number => (rad * 180) / Math.PI;
    return { right: -deg(Math.atan2(Math.sin(left), Math.cos(left))), down: deg(pitch(before) - pitch(after)) };
  };
  let last = { right: Number.NaN, down: Number.NaN };
  const settled = async (): Promise<boolean> => {
    await frames(page, 3);
    const now = await turn();
    const still = Math.abs(now.right - last.right) < 0.01 && Math.abs(now.down - last.down) < 0.01;
    last = now;
    return still && Math.hypot(now.right, now.down) > 1;
  };
  await expect.poll(settled, { timeout: 30_000 }).toBe(true);
  return last;
}

for (const [dx, dy, swiped, expected] of [
  [-150, 0, "left", "turns right"],
  [0, -200, "up", "looks down"],
] as const) {
  test(`${expected} when one finger swipes ${swiped} in the walk mode (KAN-101 AC 1)`, async ({ page, isMobile }) => {
    /** Given the walk mode on a phone, When one finger swipes left/up, Then the image follows the finger: the view turns right/looks down. */
    test.skip(!isMobile, "touch only");
    test.slow(); // gestures with software WebGL: a few fps, more under load
    await page.goto(`./?mode=walk&stats=1${LIGHT}`);
    await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
    const before = await probe(page);
    await swipe(page, dx, dy);
    const turn = await settledTurn(page, before);
    if (dx) {
      expect(turn.right).toBeGreaterThan(10);
      expect(Math.abs(turn.down)).toBeLessThan(1);
    } else {
      expect(turn.down).toBeGreaterThan(10);
      expect(Math.abs(turn.right)).toBeLessThan(1);
    }
  });
}

test("keeps the orbit direction: swiping left turns left (KAN-101 AC 2)", async ({ page, isMobile }) => {
  /** Given the orbit mode on a phone, When one finger swipes left, Then the camera orbits as before (the view turns left). */
  test.skip(!isMobile, "touch only");
  test.slow(); // gestures with software WebGL: a few fps, more under load
  await page.goto(`./?stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const before = await probe(page);
  await swipe(page, -150, 0);
  const turn = await settledTurn(page, before);
  expect(turn.right).toBeLessThan(-10);
});

test("resets the view with the button (KAN-86 AC 3)", async ({ page }) => {
  /** Given a moved camera, When "Ansicht zurücksetzen" is clicked, Then the start view is back. */
  test.slow(); // full rendering with software WebGL: a few fps, more under load
  await page.goto("./?mode=walk&stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-mode", "walk", { timeout: 30_000 });
  const start = await probe(page);
  // walk away with W (synthetic key events also work in the touch emulation), held until it
  // walked: W moves only in rendered frames
  await page.evaluate(() => window.dispatchEvent(new KeyboardEvent("keydown", { code: "KeyW" })));
  const moved = async () => {
    const { pos } = await probe(page);
    return Math.hypot(pos[0] - start.pos[0], pos[2] - start.pos[2]);
  };
  await expect.poll(moved, { timeout: 20_000 }).toBeGreaterThan(0.05);
  await page.evaluate(() => window.dispatchEvent(new KeyboardEvent("keyup", { code: "KeyW" })));
  await page.getByRole("button", { name: "Ansicht zurücksetzen" }).click();
  await expectStartView(page, start);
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
async function swipeLeft(page: Page): Promise<number> {
  const width = page.viewportSize()!.width;
  const cdp = await page.context().newCDPSession(page);
  const [x0, x1, y] = [Math.round(width * 0.8), Math.round(width * 0.3), 400];
  let last = x0;
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: x0, y, id: 1 }] });
  // few large steps: each CDP event waits for the page, and OrbitControls sums the deltas anyway
  for (let x = x0 - 25; x >= x1; x -= 25) {
    last = x;
    await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y, id: 1 }] });
  }
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  return x0 - last;
}

test("turns the orbit 90-120 degrees per screen width on touch (KAN-86 AC 2)", async ({ page, isMobile }) => {
  /** Given the orbit mode on a phone, When one finger swipes across the screen, Then the view turns 90-120 degrees per screen width. */
  test.skip(!isMobile, "touch only");
  test.slow(); // gestures with software WebGL: a few fps, more under load
  await page.goto(`./?stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const before = await probe(page);
  const swiped = await swipeLeft(page);
  // the orbit glides over the next frames
  const perWidth = await finalDegreesPerWidth(page, before, swiped);
  expect(perWidth).toBeGreaterThanOrEqual(90);
  expect(perWidth).toBeLessThanOrEqual(120);
});

test("resets the orbit while it still glides (KAN-86 AC 3)", async ({ page, isMobile }) => {
  /** Given an orbit swipe that still glides, When "Ansicht zurücksetzen" is pressed, Then the start view is back and stays. */
  // right after a swipe Chrome sometimes sends no click for the tap: the button must act anyway
  test.skip(!isMobile, "touch only");
  test.slow(); // gestures with software WebGL: a few fps, more under load
  await page.goto(`./?stats=1${LIGHT}`);
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const start = await probe(page);
  await swipeLeft(page);
  await page.getByRole("button", { name: "Ansicht zurücksetzen" }).tap();
  await expectStartView(page, start);
});

interface RenderProbe {
  lod: boolean;
  budget: () => number | null;
  level: () => number;
  levels: number;
  bottleneck: () => { ratio: boolean; budget: boolean } | null;
  splats: number;
  pixelRatio: () => number;
  renderedSplats: () => number;
}

const renderProbe = (page: Page) =>
  page.evaluate(() => {
    const v = (window as unknown as { __viewer: RenderProbe }).__viewer;
    return {
      lod: v.lod,
      budget: v.budget(),
      level: v.level(),
      levels: v.levels,
      bottleneck: v.bottleneck(),
      splats: v.splats,
      ratio: v.pixelRatio(),
      rendered: v.renderedSplats(),
    };
  });

/** Result of the measurement flight (`&bench=1`) once it is done. */
async function benchDone(page: Page): Promise<string> {
  const report = page.locator("#bench");
  await expect(report).toHaveAttribute("data-state", "done", { timeout: 90_000 });
  return (await report.textContent()) ?? "";
}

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

test("keeps full quality on a phone that meets the target (KAN-95)", async ({ page, isMobile }) => {
  /** Given a phone and a target its renderer meets (&target=0.1), When the measurement flight runs, Then all splats at the full pixel ratio throughout. */
  test.skip(!isMobile, "phones only");
  test.setTimeout(120_000);
  // software WebGL under load renders well below 1 fps (CI, parallel runs: 0.8 fps even on a
  // small canvas), so a "fast phone" is one whose target lies below that; single stalls of
  // seconds are outliers and must not count
  await page.setViewportSize({ width: 160, height: 160 });
  await page.goto("./?bench=1&target=0.1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const dpr = await page.evaluate(() => window.devicePixelRatio);
  const start = await renderProbe(page);
  expect(start.lod).toBe(true); // prepared for a reduction
  expect(start.levels).toBeGreaterThan(1);
  expect(start.budget).toBeNull();
  const report = await benchDone(page);
  // during the measured flight: all splats at the full pixel ratio (Pixel 7: 2)
  const full = Math.min(dpr, 2).toFixed(2).replace(".", ",");
  expect(report).toContain(`Budget alle · Pixel-Ratio ${full} · Stufe 0\n`);
  const r = await renderProbe(page);
  expect(r.level).toBe(0);
  expect(r.rendered).toBe(r.splats);
});

test("lowers the quality on a throttled phone along the axis that helps (KAN-95)", async ({ page, isMobile }) => {
  /** Given a phone with 4x CPU throttling (software WebGL: far below 30 fps), When the camera moves, Then the quality drops, and only along an axis whose step raised the frame rate (software WebGL: usually the budget, LoD drops splats under 2 pixels). */
  test.skip(!isMobile, "phones only");
  test.setTimeout(120_000);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await page.goto("./?stats=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 60_000 });
  const start = await renderProbe(page);
  expect(start.level).toBe(0);
  expect(start.levels).toBeGreaterThan(1);
  // the rule measures only while the camera moves: a held key moves it in every frame (orbit
  // mode, no collision); it needs a few frames per window, so wait for the state, not for a time
  await page.keyboard.down("KeyD");
  try {
    await expect.poll(async () => (await renderProbe(page)).level, { timeout: 90_000 }).toBeGreaterThan(0);
    const r = await renderProbe(page);
    if (r.ratio < start.ratio) expect(r.bottleneck?.ratio).toBe(true);
    if (r.budget !== null) {
      expect(r.bottleneck?.budget).toBe(true);
      await expect.poll(async () => (await renderProbe(page)).rendered, { timeout: 30_000 }).toBeLessThan(r.splats);
    }
  } finally {
    await page.keyboard.up("KeyD");
  }
});

test("switches Spark's LoD on when the budget is lowered (KAN-95)", async ({ page, isMobile }) => {
  /** Given a throttled phone with a fixed pixel ratio (&dpr=1: the budget is the only axis), When the camera moves, Then LoD switches on and Spark draws fewer splats. */
  test.skip(!isMobile, "phones only");
  test.setTimeout(120_000);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });
  await page.goto("./?stats=1&dpr=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 60_000 });
  const start = await renderProbe(page);
  expect(start.budget).toBeNull();
  expect(start.rendered).toBe(start.splats);
  await page.keyboard.down("KeyD");
  try {
    await expect.poll(async () => (await renderProbe(page)).budget, { timeout: 90_000 }).not.toBeNull();
    await expect.poll(async () => (await renderProbe(page)).rendered, { timeout: 30_000 }).toBeLessThan(start.splats);
    expect((await renderProbe(page)).ratio).toBe(1);
  } finally {
    await page.keyboard.up("KeyD");
  }
});

test("runs the measurement flight and shows the numbers (KAN-87)", async ({ page, isMobile }) => {
  /** Given &bench=1, When the 20 s flight ends, Then the page shows fps, min and p95 as text and input works again. */
  test.skip(isMobile, "same logic on both; heavy with software WebGL");
  test.setTimeout(120_000);
  const started = Date.now();
  await page.goto("./?bench=1");
  await expect(page.locator("body")).toHaveAttribute("data-state", "ready", { timeout: 30_000 });
  const report = page.locator("#bench");
  await expect(report).toBeVisible();
  await expect(report).toContainText("Messfahrt");
  await expect(report).toHaveAttribute("data-state", "done", { timeout: 90_000 });
  await expect(report).toContainText(/Messfahrt \(20 s\): fps [\d.,]+ · min [\d.,–]+ · p95 [\d.]+ ms/);
  await expect(report).toContainText("render=auto");
  const result = await page.evaluate(() => (window as unknown as { __bench: { frames: number; fps: number } }).__bench);
  // the flight is driven by time, and software WebGL under load renders few frames, some of them
  // stalling for seconds (CI: fewer than 10 frames, once one of about 12 s): neither the frame
  // count nor the measured span is fixed. What holds: fps is measured frames over measured time,
  // and that time lies within the run as the test saw it
  expect(result.frames).toBeGreaterThanOrEqual(1);
  expect(result.fps).toBeGreaterThan(0);
  const seconds = result.frames / result.fps;
  expect(seconds).toBeLessThanOrEqual((Date.now() - started) / 1000);
  // controls are unlocked again: the start view is back
  const { pos, start } = await probe(page);
  expect(pos[0]).toBeCloseTo(start.x, 3);
  expect(pos[2]).toBeCloseTo(start.z, 3);
});

test("resetting ends an orbit gesture in progress (KAN-86 AC 3)", async ({ page, isMobile }) => {
  /** Given a finger still dragging, When "Ansicht zurücksetzen" fires, Then later moves of that finger no longer turn the view. */
  test.skip(!isMobile, "touch only");
  test.slow(); // gestures with software WebGL: a few fps, more under load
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
  await expectStartView(page, start);
});
