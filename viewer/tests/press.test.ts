// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { onPress } from "../src/press";

const pointerUp = (pointerType: string): Event => Object.assign(new Event("pointerup"), { pointerType });

/** A button with a fake clock; `presses` counts the calls of the action. */
function button(): { target: EventTarget; presses: () => number; advance: (ms: number) => void } {
  const target = new EventTarget();
  let time = 1000;
  let count = 0;
  onPress(target, () => count++, () => time);
  return { target, presses: () => count, advance: (ms) => (time += ms) };
}

describe("toolbar buttons on touch screens (KAN-86 AC 3)", () => {
  it("acts on a tap whose click Chrome drops (tap that stops a fling)", () => {
    /** Given the view still glides after a swipe, When the button is tapped and no click follows, Then it acts anyway. */
    const b = button();
    b.target.dispatchEvent(pointerUp("touch"));
    expect(b.presses()).toBe(1);
  });

  it("acts once on a normal tap (finger lifted, then click)", () => {
    const b = button();
    b.target.dispatchEvent(pointerUp("touch"));
    b.advance(5);
    b.target.dispatchEvent(new Event("click"));
    expect(b.presses()).toBe(1);
  });

  it("acts on the click for mouse and keyboard", () => {
    const b = button();
    b.target.dispatchEvent(pointerUp("mouse"));
    b.target.dispatchEvent(new Event("click"));
    b.advance(100);
    b.target.dispatchEvent(new Event("click")); // Enter/Space: click without pointer events
    expect(b.presses()).toBe(2);
  });

  it("does not swallow a later keyboard click after a dropped tap click", () => {
    const b = button();
    b.target.dispatchEvent(pointerUp("touch"));
    b.advance(2000);
    b.target.dispatchEvent(new Event("click"));
    expect(b.presses()).toBe(2);
  });
});
