// SPDX-License-Identifier: AGPL-3.0-or-later
import { describe, expect, it } from "vitest";
import { type PressTarget, onPress } from "../src/press";

/** Button at x 0-100, y 0-40. */
class StubButton extends EventTarget implements PressTarget {
  getBoundingClientRect() {
    return { left: 0, right: 100, top: 0, bottom: 40 };
  }
}

const pointer = (type: string, pointerType: string, x = 50, pointerId = 1): Event =>
  Object.assign(new Event(type), { pointerType, pointerId, clientX: x, clientY: 20 });
/** A click; `pointerType` undefined = a browser without pointerType on clicks. */
const click = (pointerType?: string): Event =>
  pointerType === undefined ? new Event("click") : Object.assign(new Event("click"), { pointerType });

/** A button with a fake clock; `presses` counts the calls of the action. */
function button(): { target: StubButton; presses: () => number; advance: (ms: number) => void } {
  const target = new StubButton();
  let time = 1000;
  let count = 0;
  onPress(target, () => count++, () => time);
  return { target, presses: () => count, advance: (ms) => (time += ms) };
}

function tap(b: ReturnType<typeof button>, x = 50): void {
  b.target.dispatchEvent(pointer("pointerdown", "touch"));
  b.target.dispatchEvent(pointer("pointerup", "touch", x));
}

describe("toolbar buttons on touch screens (KAN-86 AC 3, KAN-97)", () => {
  it("acts on a tap whose click never comes", () => {
    /** Given the view still glides after a swipe, When the button is tapped and no click follows, Then it acts anyway. */
    const b = button();
    tap(b);
    expect(b.presses()).toBe(1);
  });

  it("acts once on a normal tap (finger lifted, then click)", () => {
    const b = button();
    tap(b);
    b.target.dispatchEvent(click("touch"));
    expect(b.presses()).toBe(1);
  });

  it("acts once when the tap's click comes late on a slow device", () => {
    /** Given a frame of over 500 ms between lifting the finger and the click, Then the click does not act again. */
    const b = button();
    tap(b);
    b.advance(2000);
    b.target.dispatchEvent(click("touch"));
    expect(b.presses()).toBe(1);
  });

  it("acts on the click for mouse and keyboard", () => {
    const b = button();
    b.target.dispatchEvent(pointer("pointerdown", "mouse"));
    b.target.dispatchEvent(pointer("pointerup", "mouse"));
    b.target.dispatchEvent(click("mouse"));
    b.target.dispatchEvent(click("")); // Enter/Space
    expect(b.presses()).toBe(2);
  });

  it("does not act when the finger slid off the button or never went down on it", () => {
    const b = button();
    tap(b, 150); // lifted outside
    b.target.dispatchEvent(pointer("pointerup", "touch")); // no pointerdown on this button
    b.target.dispatchEvent(pointer("pointerdown", "touch"));
    b.target.dispatchEvent(pointer("pointercancel", "touch"));
    b.target.dispatchEvent(pointer("pointerup", "touch"));
    expect(b.presses()).toBe(0);
  });

  it("falls back to a time window without pointerType on the click", () => {
    const b = button();
    tap(b);
    b.advance(5);
    b.target.dispatchEvent(click()); // the tap's own click
    b.advance(2000);
    b.target.dispatchEvent(click()); // a later keyboard click
    expect(b.presses()).toBe(2);
  });
});
