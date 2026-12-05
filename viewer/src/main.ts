// SPDX-License-Identifier: AGPL-3.0-or-later
// drone-scan viewer (KAN-43): loads a compressed scene (SPZ, KAN-42), renders it with Spark on
// three.js and offers orbit and walk navigation. Fully offline: no CDN, no external fonts.

import "./style.css";
import { SparkRenderer, SplatMesh } from "@sparkjsdev/spark";
import * as THREE from "three";
import { aboutView } from "./about";
import { registerServiceWorker } from "./pwa";
import { type SceneFrame, ViewerControls } from "./controls";
import { FloorMap } from "./floor";
import { FOREIGN_URL, NO_SCENE, WEBGL2_MISSING, loadFailed, progressFraction, progressText } from "./loading";
import { type Mode, parseParams } from "./params";
import { parseQuality, qualityView } from "./quality";
import { FpsMeter } from "./stats";
import { hasWebGL2 } from "./webgl";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

/** Upper bound of splat centres used for the floor map (stride sampling above). */
const FLOOR_SAMPLES = 300_000;
/** Render at most at this device pixel ratio (phones report 3; splat cost grows with pixels). */
const MAX_PIXEL_RATIO = 2;
const FOV_DEGREES = 65;
/** Longest frame time used for movement, in s (no jumps after a stalled tab). */
const MAX_FRAME_SECONDS = 0.1;

const params = parseParams(window.location.search, window.location.href);

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`#${id} missing in index.html`);
  return node as T;
}

const ui = {
  app: el<HTMLDivElement>("app"),
  loading: el<HTMLDivElement>("loading"),
  loadingText: el<HTMLParagraphElement>("loading-text"),
  progress: el<HTMLProgressElement>("loading-progress"),
  message: el<HTMLDivElement>("message"),
  messageText: el<HTMLParagraphElement>("message-text"),
  filePicker: el<HTMLLabelElement>("file-picker"),
  fileInput: el<HTMLInputElement>("file-input"),
  toolbar: el<HTMLDivElement>("toolbar"),
  modeButton: el<HTMLButtonElement>("mode-button"),
  help: el<HTMLParagraphElement>("help"),
  quality: el<HTMLDetailsElement>("quality"),
  stats: el<HTMLPreElement>("stats"),
  aboutLicense: el<HTMLParagraphElement>("about-license"),
  aboutVersion: el<HTMLParagraphElement>("about-version"),
  sourceLink: el<HTMLAnchorElement>("source-link"),
};

function renderAbout(): void {
  const view = aboutView(__BUILD_INFO__);
  ui.aboutLicense.textContent = view.licenseText;
  ui.aboutVersion.textContent = view.versionText;
  ui.sourceLink.textContent = view.linkText;
  ui.sourceLink.href = view.href;
}
renderAbout();

function showMessage(text: string, offerFile: boolean): void {
  ui.loading.hidden = true;
  ui.messageText.textContent = text;
  ui.filePicker.hidden = !offerFile;
  ui.message.hidden = false;
  document.body.dataset["state"] = "message";
}

function showProgress(loaded: number, total: number | null): void {
  ui.loading.hidden = false;
  ui.loadingText.textContent = progressText(loaded, total);
  const fraction = progressFraction(loaded, total);
  if (fraction === null) ui.progress.removeAttribute("value");
  else ui.progress.value = fraction;
}

const isTouch = window.matchMedia("(pointer: coarse)").matches;

function updateModeUi(mode: Mode): void {
  ui.modeButton.textContent = mode === "orbit" ? "Begehung" : "Orbit";
  ui.modeButton.setAttribute("aria-label", mode === "orbit" ? "Zur Begehung wechseln" : "Zum Orbit wechseln");
  ui.help.textContent =
    mode === "walk"
      ? isTouch
        ? "Wischen: umsehen · Zwei Finger: gehen"
        : "Maus ziehen: umsehen · WASD/Pfeile, Mausrad: gehen · M: Orbit"
      : isTouch
        ? "Wischen: drehen · Zwei Finger: zoomen und verschieben"
        : "Maus ziehen: drehen · Mausrad: zoomen · WASD: verschieben · M: Begehung";
  document.body.dataset["mode"] = mode;
}

function renderQuality(manifest: unknown): void {
  const q = parseQuality(manifest);
  if (!q) {
    ui.quality.hidden = true;
    return;
  }
  const view = qualityView(q);
  const summary = document.createElement("summary");
  const lamp = document.createElement("span");
  lamp.className = `lamp ${view.cssClass}`;
  lamp.setAttribute("aria-hidden", "true");
  summary.append(lamp, view.title);
  const body = document.createElement("div");
  if (view.flights.length > 0) {
    const flights = document.createElement("ul");
    flights.className = "flights";
    for (const f of view.flights) {
      const li = document.createElement("li");
      const fl = document.createElement("span");
      fl.className = `lamp ${f.cssClass}`;
      fl.setAttribute("aria-hidden", "true");
      li.append(fl, f.label);
      flights.append(li);
    }
    body.append(flights);
  }
  if (view.hints.length > 0) {
    const hints = document.createElement("ul");
    hints.className = "hints";
    for (const h of view.hints) {
      const li = document.createElement("li");
      li.textContent = h;
      hints.append(li);
    }
    body.append(hints);
  } else {
    const ok = document.createElement("p");
    ok.textContent = "Keine Hinweise zur Aufnahme.";
    body.append(ok);
  }
  ui.quality.replaceChildren(summary, body);
  ui.quality.dataset["light"] = view.cssClass;
  ui.quality.open = view.light !== "grün";
  ui.quality.hidden = false;
}

async function fetchQuality(url: string): Promise<void> {
  try {
    const response = await fetch(url);
    if (response.ok) renderQuality(await response.json());
  } catch {
    // no quality report next to the scene: no ampel (not an error)
  }
}

/** Downloads the scene with progress; null if the default scene does not exist. */
async function fetchScene(url: string, required: boolean): Promise<Uint8Array | null> {
  const response = await fetch(url);
  if (!response.ok) {
    if (!required && response.status === 404) return null;
    throw new Error(`HTTP ${response.status} für ${url}`);
  }
  const header = Number(response.headers.get("content-length"));
  // with gzip transfer encoding the header is the compressed size: use it only as an estimate
  const total = Number.isFinite(header) && header > 0 ? header : null;
  if (!response.body) return new Uint8Array(await response.arrayBuffer());
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let loaded = 0;
  showProgress(0, total);
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    loaded += value.byteLength;
    showProgress(loaded, total !== null && loaded <= total ? total : null);
  }
  const bytes = new Uint8Array(loaded);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

function sceneFrame(mesh: SplatMesh): SceneFrame {
  const count = mesh.numSplats;
  const stride = Math.max(1, Math.ceil(count / FLOOR_SAMPLES));
  const positions = new Float32Array(Math.ceil(count / stride) * 3);
  let n = 0;
  mesh.updateMatrixWorld(true);
  const world = new THREE.Vector3();
  mesh.forEachSplat((index, center) => {
    if (index % stride !== 0) return;
    world.copy(center).applyMatrix4(mesh.matrixWorld);
    positions[n++] = world.x;
    positions[n++] = world.y;
    positions[n++] = world.z;
  });
  const floor = FloorMap.fromPositions(positions.subarray(0, n));
  if (floor) {
    const c = floor.center;
    return { floor, unit: floor.roomHeight, center: new THREE.Vector3(c.x, floor.floorY + floor.eyeHeight, c.z) };
  }
  const box = mesh.getBoundingBox(true).applyMatrix4(mesh.matrixWorld);
  const size = box.getSize(new THREE.Vector3());
  return { floor: null, unit: Math.max(size.y, 1e-3), center: box.getCenter(new THREE.Vector3()) };
}

function start(): void {
  if (!hasWebGL2(() => document.createElement("canvas"))) {
    showMessage(WEBGL2_MISSING, false);
    return;
  }

  const renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: "high-performance" });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, MAX_PIXEL_RATIO));
  renderer.setSize(window.innerWidth, window.innerHeight);
  ui.app.append(renderer.domElement);

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x101418);
  const camera = new THREE.PerspectiveCamera(FOV_DEGREES, window.innerWidth / window.innerHeight, 0.01, 1000);
  scene.add(new SparkRenderer({ renderer }));

  const controls = new ViewerControls(camera, renderer.domElement, updateModeUi);
  updateModeUi("orbit");
  ui.modeButton.addEventListener("click", () => controls.setMode(controls.mode === "orbit" ? "walk" : "orbit"));

  window.addEventListener("resize", () => {
    camera.aspect = window.innerWidth / window.innerHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(window.innerWidth, window.innerHeight);
  });

  const meter = params.stats ? new FpsMeter() : null;
  ui.stats.hidden = !meter;
  let current: SplatMesh | null = null;
  let info = "";
  const clock = new THREE.Clock();
  renderer.setAnimationLoop((time) => {
    controls.update(Math.min(clock.getDelta(), MAX_FRAME_SECONDS));
    renderer.render(scene, camera);
    if (meter) {
      meter.frame(time);
      ui.stats.textContent = `${meter.summary()}\n${info}`;
    }
  });

  async function show(bytes: Uint8Array, fileName: string, loadStart: number): Promise<void> {
    ui.loadingText.textContent = "Szene wird aufbereitet …";
    ui.progress.removeAttribute("value");
    const mesh = new SplatMesh({ fileBytes: bytes, fileName });
    await mesh.initialized;
    if (current) {
      scene.remove(current);
      current.dispose();
    }
    current = mesh;
    scene.add(mesh);
    const frame = sceneFrame(mesh);
    controls.setScene(frame);
    controls.setMode(params.mode);
    const seconds = (performance.now() - loadStart) / 1000;
    info =
      `Splats: ${mesh.numSplats.toLocaleString("de-DE")}\n` +
      `Datei: ${(bytes.byteLength / 1024 / 1024).toFixed(1)} MB\n` +
      `Ladezeit: ${seconds.toFixed(1)} s` +
      (frame.floor ? "" : "\nKein Boden erkannt: Begehung ohne Kollision");
    meter?.reset();
    ui.loading.hidden = true;
    ui.message.hidden = true;
    ui.toolbar.hidden = false;
    document.body.dataset["state"] = "ready";
    // measurement hook (Q-7, Playwright) only with ?stats=1; numbers only, no scene content
    if (params.stats) Object.assign(window, {
      __viewer: {
        splats: mesh.numSplats,
        loadSeconds: seconds,
        eyeHeight: frame.floor?.eyeHeight ?? null,
        floorY: frame.floor?.floorY ?? null,
        mode: () => controls.mode,
        fps: () => meter?.fps ?? null,
        position: () => camera.position.toArray(),
      },
    });
  }

  async function loadFiles(files: FileList | File[]): Promise<void> {
    const list = [...files];
    const sceneFile = list.find((f) => /\.(spz|ply|splat|ksplat|sog)$/i.test(f.name));
    const manifestFile = list.find((f) => f.name.endsWith(".json"));
    if (manifestFile) {
      try {
        renderQuality(JSON.parse(await manifestFile.text()));
      } catch {
        ui.quality.hidden = true;
      }
    }
    if (!sceneFile) {
      if (!current) showMessage(NO_SCENE, true);
      return;
    }
    const t0 = performance.now();
    ui.message.hidden = true;
    showProgress(0, null);
    try {
      await show(new Uint8Array(await sceneFile.arrayBuffer()), sceneFile.name, t0);
    } catch (err) {
      showMessage(loadFailed(err instanceof Error ? err.message : String(err)), true);
    }
  }

  ui.fileInput.addEventListener("change", () => {
    if (ui.fileInput.files) void loadFiles(ui.fileInput.files);
  });
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    if (e.dataTransfer?.files.length) void loadFiles(e.dataTransfer.files);
  });

  if (params.foreignUrl) {
    showMessage(FOREIGN_URL, true);
    return;
  }
  void fetchQuality(params.quality);
  void (async () => {
    const t0 = performance.now();
    try {
      const bytes = await fetchScene(params.scene, params.sceneGiven);
      if (!bytes) {
        showMessage(NO_SCENE, true);
        return;
      }
      await show(bytes, params.scene.split("/").pop() || "scene.spz", t0);
    } catch (err) {
      showMessage(loadFailed(err instanceof Error ? err.message : String(err)), true);
    }
  })();
}

start();
