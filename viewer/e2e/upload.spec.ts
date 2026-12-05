// SPDX-License-Identifier: AGPL-3.0-or-later
// Upload page on a phone (KAN-30, US-015) against the in-memory fake of the chunked upload API.
// Synthetic bytes only (CLAUDE.md rule 3); the real server protocol is covered by pytest.
import { writeFileSync } from "node:fs";
import { type Page, type Route, expect, test } from "@playwright/test";
import { FakeUploadServer } from "../tests/upload-server";

const MiB = 1024 * 1024;
let video = "";

test.beforeEach(({}, testInfo) => {
  // a real file keeps its modification time when chosen again (resume key, upload-client.ts)
  video = testInfo.outputPath("flug1.mp4");
  writeFileSync(video, Buffer.alloc(20 * MiB, 7));
});

/** Answer /api/** from ``server``; ``drop`` may hold a request and then swallow it (true). */
async function serve(page: Page, server: FakeUploadServer, drop?: (route: Route) => Promise<boolean>): Promise<void> {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    if (drop && (await drop(route))) return;
    const answer = server.handle({
      method: request.method(),
      url: request.url(),
      headers: request.headers(),
      body: request.postDataBuffer(),
    });
    try {
      if (answer === "network-error") await route.abort("connectionreset");
      else {
        const body = answer.json === null ? "" : JSON.stringify(answer.json);
        await route.fulfill({ status: answer.status, headers: { "content-type": "application/json", ...answer.headers }, body });
      }
    } catch {
      // the page aborted the request (pause)
    }
  });
}

test("uploads a video in chunks, survives a dropped chunk and lists the flight (AC 1, AC 2)", async ({ page }) => {
  /** Given a scan and a 20 MiB video, When the second chunk loses the connection,
   *  Then the page retries, completes and lists the flight with its metadata. */
  const server = new FakeUploadServer();
  server.failNext = ["ok", "drop"];
  await serve(page, server);

  await page.goto("./upload.html");
  await expect(page.locator("#scan-select")).toHaveValue("wohnung-eg");
  await expect(page.locator("#flights-empty")).toBeVisible();
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-status")).toContainText("Fertig: Flug f01 (flug1.mp4)", { timeout: 20_000 });
  await expect(page.locator("#upload-progress")).toHaveJSProperty("value", 1);
  await expect(page.locator("#flight-list li")).toHaveText(["f01 · flug1.mp4 · 3840 × 2160 · 29,97 fps · 2:13 min · h264"]);
  expect(server.chunkLog).toEqual([
    "0-8388607/20971520",
    "8388608-16777215/20971520",
    "8388608-16777215/20971520",
    "16777216-20971519/20971520",
  ]);
});

test("resumes after a pause and a reload at the stored offset (AC 1)", async ({ page }) => {
  /** Given an upload paused during its second chunk, When the page is reloaded and the same file
   *  chosen again, Then the upload continues at 8 MiB instead of starting over. */
  const server = new FakeUploadServer();
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => (release = resolve));
  let chunks = 0;
  await serve(page, server, async (route) => {
    if (route.request().method() !== "POST" || !route.request().url().includes("/flights")) return false;
    if (++chunks !== 2) return false;
    await held; // the page has aborted it meanwhile
    return true;
  });
  await page.goto("./upload.html");
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();
  await expect.poll(() => chunks).toBe(2);
  await page.locator("#pause-button").click();
  await expect(page.locator("#upload-status")).toContainText("Pausiert bei 40 %");
  await expect(page.locator("#pause-button")).toHaveText("Fortsetzen");
  release();

  await page.reload();
  server.chunkLog.length = 0;
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-status")).toContainText("Fertig: Flug f01", { timeout: 20_000 });
  expect(server.chunkLog[0]).toBe("8388608-16777215/20971520");
});

test("creates a new scan before the upload", async ({ page }) => {
  const server = new FakeUploadServer();
  await serve(page, server);
  await page.goto("./upload.html");
  await page.locator("#scan-select").selectOption("__new__");
  await page.locator("#scan-name").fill("Haus OG");
  writeFileSync(video, Buffer.alloc(MiB, 1));
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-status")).toContainText("Fertig: Flug f01");
  await expect(page.locator("#scan-select")).toHaveValue("haus-og");
});

test("shows a hint instead of waiting silently while the server does not answer (KAN-85, AC 3)", async ({ page }) => {
  /** Given a server that never answers the creation of the new scan,
   *  When the upload is still being prepared 15 s later, Then the page says so with a remedy. */
  const server = new FakeUploadServer();
  await page.clock.install();
  await serve(page, server, async (route) => route.request().method() === "POST"); // held, never answered
  await page.goto("./upload.html");
  await page.locator("#scan-select").selectOption("__new__");
  await page.locator("#scan-name").fill("Haus OG");
  writeFileSync(video, Buffer.alloc(MiB, 1));
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();
  await expect(page.locator("#upload-status")).toHaveText("Upload wird vorbereitet …");

  await page.clock.fastForward(15_000);

  await expect(page.locator("#upload-status")).toContainText("Der Server antwortet seit 15 s nicht");
  await expect(page.locator("#upload-status")).toContainText("Abhilfe: WLAN prüfen");
});

test("uploads into another scan while a scan is being processed (KAN-90, AC 1)", async ({ page }) => {
  /** Given scan "Wohnung EG" with a running job, When a video goes into a new scan,
   *  Then the upload completes at once and the flight is listed. */
  const server = new FakeUploadServer();
  server.busyScans.add("wohnung-eg");
  await serve(page, server);
  await page.goto("./upload.html");
  await page.locator("#scan-select").selectOption("__new__");
  await page.locator("#scan-name").fill("Haus OG");
  writeFileSync(video, Buffer.alloc(MiB, 1));
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-status")).toContainText("Fertig: Flug f01");
  await expect(page.locator("#scan-select")).toHaveValue("haus-og");
});

test("takes over an upload into a busy scan after the job and offers reprocessing (KAN-90, AC 2)", async ({ page }) => {
  /** Given "Wohnung EG" with a running job, When a video is uploaded into it,
   *  Then the page says it is taken over after the processing; once the job ends the flight is
   *  listed and „Erneut verarbeiten“ leads to the process page. */
  const server = new FakeUploadServer();
  server.busyScans.add("wohnung-eg");
  await serve(page, server);
  await page.goto("./upload.html");
  writeFileSync(video, Buffer.alloc(MiB, 1));
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-status")).toContainText("nach der laufenden Verarbeitung übernommen");
  expect(server.flights).toEqual([]);

  server.finishJob("wohnung-eg");

  await expect(page.locator("#upload-status")).toContainText("Flug f01 (flug1.mp4) ist jetzt im Scan", { timeout: 15_000 });
  await expect(page.locator("#flight-list li")).toHaveCount(1);
  await expect(page.locator("#process-link")).toHaveText("Erneut verarbeiten");
  await expect(page.locator("#process-link")).toHaveAttribute("href", "./process.html?scan=wohnung-eg");
});

test("explains an unreachable server in German with a remedy", async ({ page }) => {
  await page.route("**/api/**", (route) => route.abort("connectionrefused"));
  await page.goto("./upload.html");
  await expect(page.locator("#upload-error-text")).toContainText("nicht erreichbar. Abhilfe:");
  await expect(page.locator("#about-license")).toContainText("AGPL-3.0-or-later"); // KAN-74
  await expect(page.locator("#source-link")).toHaveAttribute("href", /^https?:\/\//);
});

test("shows cause and hints of a refused upload", async ({ page }) => {
  /** Given a scan with a running job, When a video is uploaded, Then cause and hints appear. */
  const server = new FakeUploadServer();
  await serve(page, server);
  await page.route("**/api/scans/*/flights?**", (route) =>
    route.request().method() === "POST"
      ? route.fulfill({
          status: 409,
          json: { code: "server.job_conflict", cause: "Für diesen Scan läuft bereits ein Job.", hints: ["Abhilfe: Job abwarten."] },
        })
      : route.fallback(),
  );
  await page.goto("./upload.html");
  await page.locator("#video-input").setInputFiles(video);
  await page.locator("#start-button").click();

  await expect(page.locator("#upload-error-text")).toHaveText("Für diesen Scan läuft bereits ein Job.");
  await expect(page.locator("#upload-error-hints li")).toHaveText(["Abhilfe: Job abwarten."]);
});
