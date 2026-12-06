// SPDX-License-Identifier: AGPL-3.0-or-later
// Toolbar buttons on touch screens (KAN-86 AC 3, KAN-97): right after a swipe Chrome sometimes
// sends no click for a tap (seen in the e2e tests: pointerup on the button, then nothing), so
// "Ansicht zurücksetzen" did nothing while the view still glided. Touch buttons therefore act
// when the finger lifts, not on the click.

/** Without `pointerType` on the click (older browsers): a click this soon after a handled touch is that tap's own click, in ms. */
const TAP_CLICK_MS = 500;

/** The parts of a button `onPress` uses (an HTMLElement; a stub in unit tests). */
export interface PressTarget extends EventTarget {
  getBoundingClientRect(): { left: number; right: number; top: number; bottom: number };
}

/**
 * Calls `action` once per press: when a finger lifts from `button` (it went down there and is
 * still on it, as for a click), otherwise (mouse, keyboard) on the click.
 */
export function onPress(button: PressTarget, action: () => void, now: () => number = () => performance.now()): void {
  let touchDown: number | null = null;
  let touchUpAt = Number.NEGATIVE_INFINITY;
  button.addEventListener("pointerdown", (e) => {
    const p = e as PointerEvent;
    if (p.pointerType === "touch") touchDown = p.pointerId;
  });
  button.addEventListener("pointercancel", () => (touchDown = null));
  button.addEventListener("pointerup", (e) => {
    const p = e as PointerEvent;
    if (p.pointerType !== "touch" || p.pointerId !== touchDown) return;
    touchDown = null;
    const r = button.getBoundingClientRect();
    if (p.clientX < r.left || p.clientX > r.right || p.clientY < r.top || p.clientY > r.bottom) return;
    touchUpAt = now();
    action();
  });
  button.addEventListener("click", (e) => {
    // a tap's click comes with pointerType "touch", however late on a slow device; keyboard: ""
    const type = (e as Partial<PointerEvent>).pointerType;
    const tapClick = type === undefined ? now() - touchUpAt < TAP_CLICK_MS : type === "touch";
    touchUpAt = Number.NEGATIVE_INFINITY;
    if (!tapClick) action();
  });
}
