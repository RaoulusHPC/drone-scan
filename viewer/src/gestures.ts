// SPDX-License-Identifier: AGPL-3.0-or-later
// Pointer gestures for the walk mode (KAN-43): one finger (or mouse drag) = look around,
// two fingers = move. Two fingers drag the room like in the orbit (KAN-94): dragging down
// pulls the room closer (walk forward), dragging left walks right; spreading them moves
// forward as well. Pure logic, the DOM wiring lives in controls.ts.

export interface PointerSample {
  readonly id: number;
  readonly x: number;
  readonly y: number;
}

export interface GestureDelta {
  /** Pointer movement for looking, in CSS pixels (right/down positive); `lookInput` in
   *  sensitivity.ts turns it into a view change (on touch the image follows the finger, KAN-101). */
  readonly lookX: number;
  readonly lookY: number;
  /** Movement in CSS pixels (positive forward = move forward, positive strafe = right). */
  readonly forward: number;
  readonly strafe: number;
}

export const NO_GESTURE: GestureDelta = { lookX: 0, lookY: 0, forward: 0, strafe: 0 };

function midpoint(a: PointerSample, b: PointerSample): { x: number; y: number } {
  return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
}

function distance(a: PointerSample, b: PointerSample): number {
  return Math.hypot(a.x - b.x, a.y - b.y);
}

export class GestureTracker {
  private readonly pointers = new Map<number, PointerSample>();

  get activePointers(): number {
    return this.pointers.size;
  }

  down(p: PointerSample): void {
    this.pointers.set(p.id, p);
  }

  up(id: number): void {
    this.pointers.delete(id);
  }

  clear(): void {
    this.pointers.clear();
  }

  /** Updates one pointer and returns the resulting look/move delta. */
  move(p: PointerSample): GestureDelta {
    const previous = this.pointers.get(p.id);
    if (!previous) return NO_GESTURE;
    if (this.pointers.size === 1) {
      this.pointers.set(p.id, p);
      return { lookX: p.x - previous.x, lookY: p.y - previous.y, forward: 0, strafe: 0 };
    }
    // two or more pointers: use the first two (by insertion order); a third finger is ignored
    const [a, b] = [...this.pointers.values()];
    if (!a || !b || (a.id !== p.id && b.id !== p.id)) {
      this.pointers.set(p.id, p);
      return NO_GESTURE;
    }
    const other = a.id === p.id ? b : a;
    const beforeMid = midpoint(previous, other);
    const beforeDist = distance(previous, other);
    this.pointers.set(p.id, p);
    const afterMid = midpoint(p, other);
    const afterDist = distance(p, other);
    return {
      lookX: 0,
      lookY: 0,
      // the walker moves against the fingers, so the room follows them
      forward: afterMid.y - beforeMid.y + (afterDist - beforeDist),
      strafe: beforeMid.x - afterMid.x,
    };
  }
}
