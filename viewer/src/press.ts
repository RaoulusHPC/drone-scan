// SPDX-License-Identifier: AGPL-3.0-or-later
// Toolbar buttons on touch screens (KAN-86 AC 3): Chrome drops the click of a tap that stops a
// fling, so the first tap on "Ansicht zurücksetzen" while the view still glides after a swipe
// did nothing. Touch buttons therefore act when the finger lifts, not on the click.

/** A click this soon after a handled touch is that tap's own click, in ms. */
const TAP_CLICK_MS = 500;

/** Calls `action` once per press: on lifting a finger from `button`, otherwise (mouse, keyboard) on the click. */
export function onPress(button: EventTarget, action: () => void, now: () => number = () => performance.now()): void {
  let touchUpAt = Number.NEGATIVE_INFINITY;
  button.addEventListener("pointerup", (e) => {
    if ((e as PointerEvent).pointerType !== "touch") return;
    touchUpAt = now();
    action();
  });
  button.addEventListener("click", () => {
    const tapClick = now() - touchUpAt < TAP_CLICK_MS;
    touchUpAt = Number.NEGATIVE_INFINITY;
    if (!tapClick) action();
  });
}
