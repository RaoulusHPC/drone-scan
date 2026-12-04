// SPDX-License-Identifier: AGPL-3.0-or-later
// Frame-rate meter for the Q-7 measurement (>= 30 fps, `?stats=1`, KAN-43): average fps over
// the last second and the lowest one-second average since the scene was shown.

const WINDOW_MS = 1000;

export class FpsMeter {
  private times: number[] = [];
  private _min: number | null = null;
  private _fps: number | null = null;
  private windowStart: number | null = null;

  reset(): void {
    this.times = [];
    this._min = null;
    this._fps = null;
    this.windowStart = null;
  }

  /** Call once per rendered frame with the frame timestamp in ms. */
  frame(time: number): void {
    this.times.push(time);
    while (this.times.length > 0 && (this.times[0] as number) < time - WINDOW_MS) this.times.shift();
    if (this.windowStart === null) this.windowStart = time;
    // only report once a full window has passed (the first frames after loading are not typical)
    if (time - this.windowStart < WINDOW_MS || this.times.length < 2) return;
    const span = time - (this.times[0] as number);
    this._fps = span > 0 ? ((this.times.length - 1) * 1000) / span : null;
    if (this._fps !== null) this._min = this._min === null ? this._fps : Math.min(this._min, this._fps);
  }

  get fps(): number | null {
    return this._fps;
  }

  get min(): number | null {
    return this._min;
  }

  summary(): string {
    const f = (v: number | null): string => (v === null ? "–" : v.toFixed(0));
    return `fps: ${f(this._fps)} (min ${f(this._min)})`;
  }
}
