// SPDX-License-Identifier: AGPL-3.0-or-later
// Camera navigation (KAN-43): "Orbit" (three.js OrbitControls: one finger/left mouse rotates,
// two fingers/wheel zoom and pan) and "Begehung" (walk: one finger drags the image, mouse drag
// = look, two fingers drag the room or wheel = move, eye height above the floor). WASD/arrow keys move in both modes.
// Touch screens get their own sensitivity and smoothed walk gestures (KAN-86, sensitivity.ts).

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import type { SceneFrame } from "./frame";
import { GestureTracker } from "./gestures";
import { isMovementKey, keyMove } from "./keyboard";
import type { Mode } from "./params";
import {
  InputSmoother,
  TOUCH_PAN_SPEED,
  TOUCH_ZOOM_SPEED,
  type WalkInput,
  lookInput,
  lookRadiansPerPixel,
  moveUnitsPerPixel,
  orbitDamping,
  orbitRotateSpeed,
} from "./sensitivity";
import { type WalkState, horizontalAxes, look, placeWalker, walk } from "./walk";

/** Walking speed in room heights per second (0.5 = 1.25 m/s in a 2.5 m room). */
const KEY_SPEED = 0.5;
/** Longest frame time used for movement, in s (no jumps after a stalled tab). */
const MAX_FRAME_SECONDS = 0.1;
const WHEEL_STEP = 0.0015;
/** Orbit zoom limits in units (no zooming through the target, no getting lost outside). */
const ORBIT_MIN_DISTANCE = 0.05;
const ORBIT_MAX_DISTANCE = 4;
/** Orbit target distance ahead of the walker when switching back to orbit, in units. */
const ORBIT_TARGET_AHEAD = 0.8;
/** Near/far clipping planes as fractions/multiples of the unit. */
const CLIP_RATIO = 200;

export class ViewerControls {
  readonly orbit: OrbitControls;
  private _mode: Mode = "orbit";
  private walker: WalkState = { x: 0, y: 0, z: 0, yaw: 0, pitch: 0 };
  private readonly keys = new Set<string>();
  private readonly gestures = new GestureTracker();
  /** Touch walk input not applied yet (released frame by frame in `update`). */
  private readonly smoother = new InputSmoother();
  private frame: SceneFrame | null = null;
  /** While locked (measurement flight, KAN-87) no input moves the camera. */
  private locked = false;
  private readonly abort = new AbortController();

  constructor(
    private readonly camera: THREE.PerspectiveCamera,
    private readonly dom: HTMLElement,
    private readonly onModeChange: (mode: Mode) => void = () => undefined,
  ) {
    this.orbit = new OrbitControls(camera, dom);
    this.orbit.enableDamping = true;
    this.orbit.screenSpacePanning = true;
    const signal = this.abort.signal;
    window.addEventListener("keydown", (e) => this.onKey(e, true), { signal });
    window.addEventListener("keyup", (e) => this.onKey(e, false), { signal });
    window.addEventListener("blur", () => this.keys.clear(), { signal });
    dom.addEventListener("pointerdown", (e) => this.onPointerDown(e), { signal });
    dom.addEventListener("pointermove", (e) => this.onPointerMove(e), { signal });
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"] as const) {
      dom.addEventListener(type, (e) => this.gestures.up(e.pointerId), { signal });
    }
    dom.addEventListener("wheel", (e) => this.onWheel(e), { signal, passive: false });
  }

  get mode(): Mode {
    return this._mode;
  }

  /** Locks out all input (someone else drives the camera); unlocking returns to the start view. */
  setLocked(locked: boolean): void {
    if (locked === this.locked) return;
    this.locked = locked;
    this.orbit.enabled = !locked && this._mode === "orbit";
    this.gestures.clear();
    this.smoother.clear();
    this.keys.clear();
    if (!locked) this.resetView();
  }

  /** Frames the loaded scene and shows its start view (inside the room at eye height). */
  setScene(frame: SceneFrame): void {
    this.frame = frame;
    const { unit } = frame;
    this.camera.near = unit / CLIP_RATIO;
    this.camera.far = unit * CLIP_RATIO;
    this.camera.updateProjectionMatrix();
    this.orbit.minDistance = unit * ORBIT_MIN_DISTANCE;
    this.orbit.maxDistance = unit * ORBIT_MAX_DISTANCE;
    this.resetView();
  }

  /** Back to the start view of the scene ("Ansicht zurücksetzen"), in the current mode. */
  resetView(): void {
    const frame = this.frame;
    if (!frame) return;
    const { position, target, yaw } = frame.start;
    this.gestures.clear();
    this.smoother.clear();
    this.keys.clear();
    // end a gesture in progress: OrbitControls would otherwise keep following a finger that is
    // still down (or whose late move events arrive on a slow device) and turn the view away again
    this.orbit.disconnect();
    this.orbit.connect(this.dom);
    if (this._mode === "walk") {
      this.walker = placeWalker(position.x, position.z, yaw, position.y, frame.floor);
      this.applyWalker();
      return;
    }
    // without damping, update() applies the rest of the last gesture's momentum at once and
    // clears it; the second pass then sets the start pose exactly
    const damping = this.orbit.enableDamping;
    this.orbit.enableDamping = false;
    for (let pass = 0; pass < 2; pass++) {
      this.orbit.target.set(target.x, target.y, target.z);
      this.camera.position.set(position.x, position.y, position.z);
      this.orbit.update();
    }
    this.orbit.enableDamping = damping;
  }

  setMode(mode: Mode): void {
    if (mode === this._mode) return;
    this._mode = mode;
    this.gestures.clear();
    this.smoother.clear();
    const frame = this.frame;
    if (mode === "walk") {
      this.orbit.enabled = false;
      this.placeWalkerAtCamera();
    } else {
      this.orbit.enabled = !this.locked;
      const { fx, fz } = horizontalAxes(this.walker.yaw);
      const d = (frame?.unit ?? 1) * ORBIT_TARGET_AHEAD;
      this.orbit.target.set(this.camera.position.x + fx * d, this.camera.position.y, this.camera.position.z + fz * d);
      this.orbit.update();
    }
    this.onModeChange(mode);
  }

  /** One frame: `dt` is the real frame time in s (movement uses at most MAX_FRAME_SECONDS of it). */
  update(dt: number): void {
    if (this.locked) return;
    const moveDt = Math.min(dt, MAX_FRAME_SECONDS);
    const move = keyMove(this.keys);
    const step = (this.frame?.unit ?? 1) * KEY_SPEED * moveDt;
    if (this._mode === "walk") {
      if (!this.smoother.idle) this.applyInput(this.smoother.take(moveDt));
      if (move.forward || move.strafe) {
        this.walker = walk(this.walker, move.forward * step, move.strafe * step, this.frame?.floor ?? null);
      }
      this.applyWalker();
      return;
    }
    if (move.forward || move.strafe) {
      // orbit: move camera and target together in the horizontal view direction
      const dir = this.camera.getWorldDirection(new THREE.Vector3());
      const { fx, fz, rx, rz } = horizontalAxes(Math.atan2(-dir.x, -dir.z));
      const offset = new THREE.Vector3(fx * move.forward + rx * move.strafe, 0, fz * move.forward + rz * move.strafe);
      offset.multiplyScalar(step);
      this.camera.position.add(offset);
      this.orbit.target.add(offset);
    }
    // the glide lasts as long on a slow device as at 60 fps (not 60 frames): real frame time,
    // a long frame only ends the glide sooner
    this.orbit.dampingFactor = orbitDamping(dt);
    this.orbit.update();
  }

  dispose(): void {
    this.abort.abort();
    this.orbit.dispose();
  }

  /** Puts the walker on the floor below the current camera, looking the same way. */
  private placeWalkerAtCamera(): void {
    const dir = this.camera.getWorldDirection(new THREE.Vector3());
    const yaw = Math.atan2(-dir.x, -dir.z);
    const p = this.camera.position;
    this.walker = placeWalker(p.x, p.z, yaw, this.frame?.center.y ?? p.y, this.frame?.floor ?? null);
    this.applyWalker();
  }

  private applyWalker(): void {
    const w = this.walker;
    this.camera.position.set(w.x, w.y, w.z);
    this.camera.rotation.set(w.pitch, w.yaw, 0, "YXZ");
  }

  private onKey(e: KeyboardEvent, down: boolean): void {
    if (this.locked || e.target instanceof HTMLInputElement) return;
    if (down && !e.repeat && e.code === "KeyM") {
      this.setMode(this._mode === "orbit" ? "walk" : "orbit");
      return;
    }
    if (!isMovementKey(e.code) && !e.code.startsWith("Shift")) return;
    if (down) this.keys.add(e.code);
    else this.keys.delete(e.code);
    if (isMovementKey(e.code)) e.preventDefault(); // arrows would scroll the page
  }

  private applyInput(input: WalkInput): void {
    if (input.yaw || input.pitch) this.walker = look(this.walker, input.yaw, input.pitch, 1);
    if (input.forward || input.strafe) {
      this.walker = walk(this.walker, input.forward, input.strafe, this.frame?.floor ?? null);
    }
  }

  private onPointerDown(e: PointerEvent): void {
    if (this.locked) return;
    if (this._mode !== "walk") {
      // OrbitControls reads these on every move; its own pointerdown listener ran first
      const touch = e.pointerType === "touch";
      this.orbit.rotateSpeed = touch ? orbitRotateSpeed(this.dom.clientWidth, this.dom.clientHeight) : 1;
      this.orbit.zoomSpeed = touch ? TOUCH_ZOOM_SPEED : 1;
      this.orbit.panSpeed = touch ? TOUCH_PAN_SPEED : 1;
      return;
    }
    this.dom.setPointerCapture(e.pointerId);
    this.gestures.down({ id: e.pointerId, x: e.clientX, y: e.clientY });
  }

  private onPointerMove(e: PointerEvent): void {
    if (this.locked || this._mode !== "walk") return;
    const d = this.gestures.move({ id: e.pointerId, x: e.clientX, y: e.clientY });
    if (!d.lookX && !d.lookY && !d.forward && !d.strafe) return;
    const touch = e.pointerType === "touch";
    const width = this.dom.clientWidth || 1;
    const height = this.dom.clientHeight || 1;
    const radians = lookRadiansPerPixel(touch, this.camera.fov, width, height);
    const units = moveUnitsPerPixel(touch, this.frame?.unit ?? 1, height);
    const input = { ...lookInput(d.lookX, d.lookY, touch, radians), forward: d.forward * units, strafe: d.strafe * units };
    if (touch) this.smoother.add(input); // smoothed with a short glide in update()
    else this.applyInput(input); // mouse: direct, as before
  }

  private onWheel(e: WheelEvent): void {
    if (this.locked || this._mode !== "walk") return;
    e.preventDefault();
    const distance = -e.deltaY * WHEEL_STEP * (this.frame?.unit ?? 1);
    this.walker = walk(this.walker, distance, 0, this.frame?.floor ?? null);
  }
}
