// SPDX-License-Identifier: AGPL-3.0-or-later
// Desktop movement keys (KAN-43): WASD or arrow keys, Shift = faster. Uses KeyboardEvent.code,
// so the physical key position counts (W on QWERTZ and QWERTY alike).

const FORWARD = new Set(["KeyW", "ArrowUp"]);
const BACKWARD = new Set(["KeyS", "ArrowDown"]);
const LEFT = new Set(["KeyA", "ArrowLeft"]);
const RIGHT = new Set(["KeyD", "ArrowRight"]);
const FAST = new Set(["ShiftLeft", "ShiftRight"]);

export const FAST_FACTOR = 2.5;

export function isMovementKey(code: string): boolean {
  return FORWARD.has(code) || BACKWARD.has(code) || LEFT.has(code) || RIGHT.has(code);
}

export interface KeyMove {
  /** -1..1 each (normalised so diagonals are not faster), times FAST_FACTOR with Shift. */
  readonly forward: number;
  readonly strafe: number;
}

export function keyMove(pressed: ReadonlySet<string>): KeyMove {
  const has = (keys: Set<string>): number => ([...keys].some((k) => pressed.has(k)) ? 1 : 0);
  let forward = has(FORWARD) - has(BACKWARD);
  let strafe = has(RIGHT) - has(LEFT);
  const length = Math.hypot(forward, strafe);
  if (length > 0) {
    const factor = (has(FAST) ? FAST_FACTOR : 1) / length;
    forward *= factor;
    strafe *= factor;
  }
  return { forward, strafe };
}
