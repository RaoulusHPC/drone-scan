// SPDX-License-Identifier: AGPL-3.0-or-later
// Camera navigation (KAN-43): "Orbit" (three.js OrbitControls: one finger/left mouse rotates,
// two fingers/wheel zoom and pan) and "Begehung" (walk: swipe/mouse drag = look, two fingers
// or wheel = move, eye height above the floor). WASD/arrow keys move in both modes.

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import type { FloorMap } from "./floor";
import { GestureTracker } from "./gestures";
import { isMovementKey, keyMove } from "./keyboard";
import type { Mode } from "./params";
import { type WalkState, horizontalAxes, look, placeWalker, walk } from "./walk";

/** Walking speed in room heights per second (0.5 = 1.25 m/s in a 2.5 m room). */
const KEY_SPEED = 0.5;
/** Two-finger/wheel movement: a drag over the full screen height moves this many room heights. */
const DRAG_DISTANCE = 1.5;
const WHEEL_STEP = 0.0015;
/** Start view in orbit mode: camera offset from the scene centre, in units (up, back). */
const ORBIT_START_UP = 0.3;
const ORBIT_START_BACK = 1.2;
/** Orbit target distance ahead of the walker when switching back to orbit, in units. */
const ORBIT_TARGET_AHEAD = 0.8;
/** Near/far clipping planes as fractions/multiples of the unit. */
const CLIP_RATIO = 200;

export interface SceneFrame {
  /** Characteristic size (room height, or bounding box height without a floor map). */
  readonly unit: number;
  readonly center: THREE.Vector3;
  readonly floor: FloorMap | null;
}

export class ViewerControls {
  readonly orbit: OrbitControls;
  private _mode: Mode = "orbit";
  private walker: WalkState = { x: 0, y: 0, z: 0, yaw: 0, pitch: 0 };
  private readonly keys = new Set<string>();
  private readonly gestures = new GestureTracker();
  private frame: SceneFrame | null = null;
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

  /** Frames the loaded scene: orbit around its centre from inside the room. */
  setScene(frame: SceneFrame): void {
    this.frame = frame;
    const { center, unit } = frame;
    this.camera.near = unit / CLIP_RATIO;
    this.camera.far = unit * CLIP_RATIO;
    this.camera.updateProjectionMatrix();
    this.orbit.target.copy(center);
    this.camera.position.copy(center).add(new THREE.Vector3(0, unit * ORBIT_START_UP, unit * ORBIT_START_BACK));
    this.orbit.update();
    if (this._mode === "walk") this.placeWalkerAtCamera(); // a new scene while walking
  }

  setMode(mode: Mode): void {
    if (mode === this._mode) return;
    this._mode = mode;
    this.gestures.clear();
    const frame = this.frame;
    if (mode === "walk") {
      this.orbit.enabled = false;
      this.placeWalkerAtCamera();
    } else {
      this.orbit.enabled = true;
      const { fx, fz } = horizontalAxes(this.walker.yaw);
      const d = (frame?.unit ?? 1) * ORBIT_TARGET_AHEAD;
      this.orbit.target.set(this.camera.position.x + fx * d, this.camera.position.y, this.camera.position.z + fz * d);
      this.orbit.update();
    }
    this.onModeChange(mode);
  }

  update(dt: number): void {
    const move = keyMove(this.keys);
    const step = (this.frame?.unit ?? 1) * KEY_SPEED * dt;
    if (this._mode === "walk") {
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
    if (e.target instanceof HTMLInputElement) return;
    if (down && !e.repeat && e.code === "KeyM") {
      this.setMode(this._mode === "orbit" ? "walk" : "orbit");
      return;
    }
    if (!isMovementKey(e.code) && !e.code.startsWith("Shift")) return;
    if (down) this.keys.add(e.code);
    else this.keys.delete(e.code);
    if (isMovementKey(e.code)) e.preventDefault(); // arrows would scroll the page
  }

  private onPointerDown(e: PointerEvent): void {
    if (this._mode !== "walk") return;
    this.dom.setPointerCapture(e.pointerId);
    this.gestures.down({ id: e.pointerId, x: e.clientX, y: e.clientY });
  }

  private onPointerMove(e: PointerEvent): void {
    if (this._mode !== "walk") return;
    const d = this.gestures.move({ id: e.pointerId, x: e.clientX, y: e.clientY });
    const height = this.dom.clientHeight || 1;
    if (d.lookX || d.lookY) {
      const radiansPerPixel = THREE.MathUtils.degToRad(this.camera.fov) / height;
      this.walker = look(this.walker, d.lookX, d.lookY, radiansPerPixel);
    }
    if (d.forward || d.strafe) {
      const perPixel = ((this.frame?.unit ?? 1) * DRAG_DISTANCE) / height;
      this.walker = walk(this.walker, d.forward * perPixel, d.strafe * perPixel, this.frame?.floor ?? null);
    }
  }

  private onWheel(e: WheelEvent): void {
    if (this._mode !== "walk") return;
    e.preventDefault();
    const distance = -e.deltaY * WHEEL_STEP * (this.frame?.unit ?? 1);
    this.walker = walk(this.walker, distance, 0, this.frame?.floor ?? null);
  }
}
