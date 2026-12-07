// SPDX-License-Identifier: AGPL-3.0-or-later
// Pre-flight capture guide (KAN-66, US-051) against a fake GET /api/capture-guide; the real
// endpoint and its wording are covered by tests/test_capture_guide.py.
import { type Locator, type Page, expect, test } from "@playwright/test";
import type { CaptureGuide } from "../src/guide-view";

function guide(maxTurn = 30): CaptureGuide {
  return {
    checklist: [
      { id: "light", title: "Licht", details: ["Licht einschalten und möglichst bei Tageslicht aufnehmen."] },
      { id: "doors", title: "Türen", details: ["Innentüren ganz öffnen und Durchgänge frei räumen."] },
      { id: "tags", title: "AprilTags", details: ["2 bis 4 AprilTags (tag36h11) mit bekannter Kantenlänge pro Wohnung."] },
      { id: "propeller_guard", title: "Propellerschutz", details: ["Propellerschutz montieren."] },
      { id: "battery", title: "Akku", details: ["Akkus voll laden, Ersatzakku bereitlegen."] },
      { id: "flight", title: "Langsam fliegen", details: [`Langsamer drehen und schwenken: höchstens ${maxTurn} °/s.`] },
    ],
    pattern: [
      { id: "circle_room", text: "Jeden Raum einmal umrunden, Wände in 1 bis 1,5 m Abstand." },
      { id: "doorways_twice", text: "Türdurchgänge doppelt fliegen (hin und zurück)." },
    ],
    max_speed_m_s: 0.5,
    max_turn_deg_s: maxTurn,
    wall_distance_m: [1, 1.5],
  };
}

async function serve(page: Page, body: CaptureGuide): Promise<void> {
  await page.unroute("**/api/capture-guide");
  await page.route("**/api/capture-guide", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) }),
  );
}

async function unreachable(page: Page): Promise<void> {
  await page.unroute("**/api/capture-guide");
  await page.route("**/api/capture-guide", (route) => route.abort("connectionrefused"));
}

/** A real tap on touch devices, a click on the desktop (lessons learned KAN-97). */
async function press(target: Locator, isMobile: boolean): Promise<void> {
  if (isMobile) await target.tap();
  else await target.click();
}

test("shows the checklist and the flight pattern with the server's values (AC 1 + 2)", async ({ page }) => {
  /** Given a server whose profile turns at most 45 °/s, When the guide opens, Then it lists light,
   *  doors, tags, propeller guard and battery, and the graphic and steps show the server values. */
  await serve(page, guide(45));
  await page.goto("./guide.html");

  await expect(page.locator("body")).toHaveAttribute("data-state", "live");
  await expect(page.locator("#checklist .item-title")).toHaveText(["Licht", "Türen", "AprilTags", "Propellerschutz", "Akku", "Langsam fliegen"]);
  await expect(page.locator('li[data-item="flight"]')).toContainText("höchstens 45 °/s");
  await expect(page.locator("#label-turn")).toHaveText("≤ 45 °/s");
  await expect(page.locator("#label-speed")).toHaveText("≤ 0,5 m/s");
  await expect(page.locator("#label-wall")).toHaveText("1–1,5 m");
  await expect(page.locator("#pattern-steps li")).toHaveText([/Jeden Raum einmal umrunden/, /Türdurchgänge doppelt/]);
  await expect(page.locator("#guide-progress")).toHaveText("0 von 6 erledigt");
});

test("keeps the ticks on the device and resets them", async ({ page, isMobile }) => {
  /** Given the guide, When items are ticked and the page is reloaded, Then the ticks remain;
   *  when all are ticked it reports readiness; "Alle Häkchen entfernen" clears them. */
  await serve(page, guide());
  await page.goto("./guide.html");
  await expect(page.locator("body")).toHaveAttribute("data-state", "live");

  await press(page.locator('li[data-item="light"] label'), isMobile);
  await press(page.locator('li[data-item="battery"] label'), isMobile);
  await expect(page.locator("#check-light")).toBeChecked();
  await expect(page.locator("#guide-progress")).toHaveText("2 von 6 erledigt");

  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-state", "live");
  await expect(page.locator("#check-light")).toBeChecked();
  await expect(page.locator("#check-battery")).toBeChecked();
  await expect(page.locator("#check-doors")).not.toBeChecked();

  for (const id of ["doors", "tags", "propeller_guard", "flight"]) await press(page.locator(`li[data-item="${id}"] label`), isMobile);
  await expect(page.locator("#guide-progress")).toHaveText("Alles erledigt: bereit zum Flug.");
  await expect(page.locator("body")).toHaveAttribute("data-ready", "true");

  await press(page.locator("#reset-button"), isMobile);
  await expect(page.locator("#checklist input:checked")).toHaveCount(0);
  await expect(page.locator("#guide-progress")).toHaveText("0 von 6 erledigt");
});

test("shows the saved checklist when the server is unreachable", async ({ page }) => {
  /** Given the guide was loaded once, When the server is unreachable (in the flat), Then the saved
   *  checklist is shown with its date. */
  await serve(page, guide(40));
  await page.goto("./guide.html");
  await expect(page.locator("body")).toHaveAttribute("data-state", "live");

  await unreachable(page);
  await page.reload();

  await expect(page.locator("body")).toHaveAttribute("data-state", "saved");
  await expect(page.locator("#guide-saved")).toContainText("Stand vom");
  await expect(page.locator("#label-turn")).toHaveText("≤ 40 °/s");
  await expect(page.locator("#guide-error")).toBeHidden();
});

test("tells cause and remedy when the server is unreachable and nothing is saved", async ({ page }) => {
  /** Given a device without a saved guide, When the server is unreachable, Then an error names
   *  the cause and the remedy, and no empty checklist is shown. */
  await unreachable(page);
  await page.goto("./guide.html");

  await expect(page.locator("body")).toHaveAttribute("data-state", "error");
  await expect(page.locator("#guide-error-text")).toContainText("nicht erreichbar");
  await expect(page.locator("#guide-error-hints li").first()).toContainText("drone-scan serve");
  await expect(page.locator("#guide-content")).toBeHidden();
});

test("names the remedy when the server is outdated or answers nonsense", async ({ page }) => {
  /** Given no saved guide, When the server answers 404 (before KAN-66) or an invalid body, Then the
   *  error names cause and remedy (`make setup`), and no empty checklist is shown. */
  for (const [status, body, cause] of [
    [404, JSON.stringify({ code: "server.not_found", cause: "x", hints: [] }), "älterer Stand"],
    [200, JSON.stringify({ checklist: "kaputt" }), "keine gültige Checkliste"],
  ] as const) {
    await page.unroute("**/api/capture-guide");
    await page.route("**/api/capture-guide", (route) => route.fulfill({ status, contentType: "application/json", body }));
    await page.goto("./guide.html");
    await expect(page.locator("body")).toHaveAttribute("data-state", "error");
    await expect(page.locator("#guide-error-text")).toContainText(cause);
    await expect(page.locator("#guide-error-hints li").first()).toContainText("make setup");
    await expect(page.locator("#guide-content")).toBeHidden();
  }
});

test("is linked from the upload page and the scan overview", async ({ page }) => {
  await serve(page, guide());
  await page.route("**/api/scans", (route) => route.fulfill({ status: 200, contentType: "application/json", body: "[]" }));
  for (const path of ["./upload.html", "./scans.html"]) {
    await page.goto(path);
    await expect(page.locator('a[href="./guide.html"]')).toBeVisible();
  }
});
