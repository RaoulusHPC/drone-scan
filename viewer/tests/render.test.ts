// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { LOD_RENDER_SCALE, TOUCH_SPLAT_BUDGETS, renderSettings } from "../src/render";

const phone = { touch: true, devicePixelRatio: 3 };
const desktop = { touch: false, devicePixelRatio: 1 };
const auto = { render: "auto", budget: null, dpr: null } as const;

describe("renderSettings (KAN-87, KAN-95)", () => {
  it("prepares the adaptive budgets on phones by default, without a fixed budget", () => {
    /** Given a phone without URL switches, When the settings are made, Then a LoD tree, no fixed budget, the touch budgets and pixel ratio 1-2. */
    expect(renderSettings(auto, phone)).toEqual({
      lod: true,
      budget: null,
      budgets: TOUCH_SPLAT_BUDGETS,
      lodRenderScale: LOD_RENDER_SCALE,
      pixelRatio: [1, 2],
    });
  });

  it("keeps all splats on the desktop", () => {
    expect(renderSettings(auto, desktop)).toMatchObject({ lod: false, budget: null, budgets: [], pixelRatio: [1, 1] });
  });

  it("reproduces the state before KAN-87 with render=max", () => {
    /** Given render=max on a phone, When the settings are made, Then no LoD and a fixed pixel ratio of 2 (as before). */
    expect(renderSettings({ ...auto, render: "max" }, phone)).toEqual({
      lod: false,
      budget: null,
      budgets: [],
      lodRenderScale: 1,
      pixelRatio: [2, 2],
    });
  });

  it("takes budget and dpr from the URL", () => {
    expect(renderSettings({ ...auto, budget: 200_000, dpr: 1.5 }, desktop)).toMatchObject({
      lod: true,
      budget: 200_000,
      budgets: [],
      pixelRatio: [1.5, 1.5],
    });
    expect(renderSettings({ render: "max", budget: 200_000, dpr: 1.25 }, phone)).toMatchObject({
      lod: false,
      pixelRatio: [1.25, 1.25],
    });
  });
});
