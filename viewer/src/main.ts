// SPDX-License-Identifier: AGPL-3.0-or-later
// drone-scan viewer (KAN-43): loads a compressed scene (SPZ, KAN-42), renders it with Spark on
// three.js and offers orbit and walk navigation. Fully offline: no CDN, no external fonts.

import "./style.css";
import { SparkRenderer, SplatMesh } from "@sparkjsdev/spark";
import * as THREE from "three";
import { aboutView, bundleId } from "./about";
import { AdaptiveQuality, optionsForTarget } from "./adaptive";
import { BenchRun, benchReport } from "./bench";
import { registerServiceWorker } from "./pwa";
import { ViewerControls } from "./controls";
import { FloorMap } from "./floor";
import { type SceneFrame, computeFrame } from "./frame";
import { FOREIGN_URL, NO_SCENE, WEBGL2_MISSING, loadFailed, progressFraction, progressText } from "./loading";
import { viewerNote } from "./model-view";
import { type Mode, parseParams } from "./params";
import { onPress } from "./press";
import { renderQuality } from "./quality-panel";
import { qualityAxes, renderSettings } from "./render";
import { FpsMeter } from "./stats";
import { hasWebGL2 } from "./webgl";

registerServiceWorker(window, import.meta.env.PROD); // installable PWA (KAN-54)

/** Upper bound of splat centres used for the floor map (stride sampling above). */
const FLOOR_SAMPLES = 300_000;
const FOV_DEGREES = 65;
/** Camera counts as moving above this step (share of the room height) or turn (as OrbitControls). */
const MOVE_EPSILON = 1e-4;
const TURN_EPSILON = 1e-6;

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
  resetButton: el<HTMLButtonElement>("reset-button"),
  statsButton: el<HTMLButtonElement>("stats-button"),
  help: el<HTMLParagraphElement>("help"),
  modelAsOf: el<HTMLParagraphElement>("model-asof"),
  quality: el<HTMLDetailsElement>("quality"),
  stats: el<HTMLPreElement>("stats"),
  bench: el<HTMLPreElement>("bench"),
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
        ? "Ein Finger: Bild ziehen · Zwei Finger: Raum ziehen, spreizen: vor"
        : "Maus ziehen: umsehen · WASD/Pfeile, Mausrad: gehen · M: Orbit"
      : isTouch
        ? "Wischen: drehen · Zwei Finger: zoomen und verschieben"
        : "Maus ziehen: drehen · Mausrad: zoomen · WASD: verschieben · M: Begehung";
  document.body.dataset["mode"] = mode;
}

async function fetchQuality(url: string): Promise<void> {
  try {
    const response = await fetch(url);
    if (response.ok) renderQuality(ui.quality, await response.json());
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
  const sample = positions.subarray(0, n);
  return computeFrame(sample, FloorMap.fromPositions(sample));
}

function start(): void {
  if (!hasWebGL2(() => document.createElement("canvas"))) {
    showMessage(WEBGL2_MISSING, false);
    return;
  }

  // resolution and splat budget per device and URL (KAN-87, render.ts); the adaptive quality
  // (KAN-95) starts with full quality once the scene is shown
  const settings = renderSettings(params, { touch: isTouch, devicePixelRatio: window.devicePixelRatio });
  const maxRatio = settings.pixelRatio[1];
  const bundle = bundleId(import.meta.url);
  const buildText = `${aboutView(__BUILD_INFO__).versionText}${bundle ? ` · Build ${bundle}` : ""}`;
  const renderText =
    params.renderUnknown === null ? params.render : `${params.render} (unbekannter Wert „${params.renderUnknown}“)`;
  let adaptive: AdaptiveQuality | null = null;
  const renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: "high-performance" });
  renderer.setPixelRatio(maxRatio);
  renderer.setSize(window.innerWidth, window.innerHeight);
  ui.app.append(renderer.domElement);

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x101418);
  const camera = new THREE.PerspectiveCamera(FOV_DEGREES, window.innerWidth / window.innerHeight, 0.01, 1000);
  const spark = new SparkRenderer({
    renderer,
    lodRenderScale: settings.lodRenderScale,
    ...(settings.budget !== null ? { lodSplatCount: settings.budget } : {}),
  });
  scene.add(spark);

  const controls = new ViewerControls(camera, renderer.domElement, updateModeUi);
  updateModeUi("orbit");
  onPress(ui.modeButton, () => controls.setMode(controls.mode === "orbit" ? "walk" : "orbit"));
  onPress(ui.resetButton, () => controls.resetView());

  window.addEventListener("resize", () => {
    camera.aspect = window.innerWidth / window.innerHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(window.innerWidth, window.innerHeight);
  });

  // fps overlay (Q-7): `?stats=1` or the "fps" switch in the toolbar (KAN-86)
  let meter: FpsMeter | null = null;
  let statsOn = false;
  const showStats = (on: boolean): void => {
    statsOn = on;
    meter = on ? new FpsMeter() : null;
    ui.stats.hidden = !on;
    ui.statsButton.setAttribute("aria-pressed", String(on));
  };
  showStats(params.stats);
  onPress(ui.statsButton, () => showStats(!statsOn));
  let current: SplatMesh | null = null;
  let totalSplats = 0;
  let sceneBytes = 0;
  let sceneUnit = 1;
  let info = "";
  let bench: { run: BenchRun; ratios: [number, number]; levels: [number, number]; budget: number | null } | null = null;
  const lastPose = { position: new THREE.Vector3(), quaternion: new THREE.Quaternion() };
  const clock = new THREE.Clock();
  renderer.setAnimationLoop((time) => {
    const dt = clock.getDelta();
    controls.update(dt);
    if (bench) runBench(time);
    // adaptive quality: measured only while the camera moves (KAN-87, KAN-95)
    if (adaptive && current) {
      // with a tolerance: OrbitControls damping keeps nudging the camera by invisible amounts
      const step = MOVE_EPSILON * sceneUnit;
      const moving =
        lastPose.position.distanceToSquared(camera.position) > step * step ||
        8 * (1 - Math.abs(lastPose.quaternion.dot(camera.quaternion))) > TURN_EPSILON;
      lastPose.position.copy(camera.position);
      lastPose.quaternion.copy(camera.quaternion);
      adaptive.update(dt, moving);
      const { ratio, budget, level } = adaptive;
      if (ratio !== renderer.getPixelRatio()) renderer.setPixelRatio(ratio);
      current.enableLod = budget !== null;
      if (budget !== null) spark.lodSplatCount = budget;
      if (bench && bench.run.measuring) {
        bench.ratios = [Math.min(bench.ratios[0], ratio), Math.max(bench.ratios[1], ratio)];
        bench.levels = [Math.min(bench.levels[0], level), Math.max(bench.levels[1], level)];
        if (budget !== null) bench.budget = Math.min(bench.budget ?? Infinity, budget);
      }
    }
    renderer.render(scene, camera);
    if (meter) {
      meter.frame(time);
      const ratio = `Pixel-Ratio: ${renderer.getPixelRatio().toFixed(2)}`;
      const level = adaptive
        ? `\nStufe ${adaptive.level}/${adaptive.levels - 1} · Budget ${adaptive.budget?.toLocaleString("de-DE") ?? "alle"}`
        : "";
      const unknown = params.renderUnknown === null ? "" : `\nrender=${renderText}`;
      ui.stats.textContent = `${meter.summary()}\n${info}\n${ratio}${level}${unknown}`;
    }
  });

  /** One frame of the measurement flight (`?bench=1`): drive the camera, report at the end. */
  function runBench(time: number): void {
    if (!bench) return;
    const state = bench.run.frame(time);
    if (state.phase === "done") {
      const report = benchReport(state.summary, {
        splats: totalSplats,
        fileBytes: sceneBytes,
        budget: adaptive ? bench.budget : settings.budget,
        render: renderText,
        ratio: adaptive ? bench.ratios : [renderer.getPixelRatio(), renderer.getPixelRatio()],
        levels: adaptive ? bench.levels : [0, 0],
        noEffect: adaptive
          ? [
              ...(adaptive.bottleneck.ratio ? [] : ["Pixel-Ratio"]),
              ...(adaptive.bottleneck.budget ? [] : ["Budget"]),
            ]
          : [],
        version: buildText,
      });
      ui.bench.textContent = report;
      ui.bench.dataset["state"] = "done";
      Object.assign(window, { __bench: { ...state.summary, report } });
      bench = null;
      controls.setLocked(false);
      return;
    }
    const { position: p, lookAt: l } = state.pose;
    camera.position.set(p.x, p.y, p.z);
    camera.lookAt(l.x, l.y, l.z);
    ui.bench.textContent =
      state.phase === "warmup"
        ? `Messfahrt startet in ${Math.ceil(state.remaining)} s … bitte nicht berühren`
        : `Messfahrt läuft … noch ${Math.ceil(state.remaining)} s`;
  }

  async function show(bytes: Uint8Array, fileName: string, loadStart: number): Promise<void> {
    ui.loadingText.textContent = "Szene wird aufbereitet …";
    ui.progress.removeAttribute("value");
    adaptive = null; // the quality ladder depends on the scene size
    // LoD only with a fixed budget; the adaptive quality switches it per frame (KAN-95)
    const mesh = new SplatMesh({ fileBytes: bytes, fileName, enableLod: settings.budget !== null });
    await mesh.initialized;
    if (current) {
      scene.remove(current);
      current.dispose();
    }
    current = mesh;
    scene.add(mesh);
    // with LoD, Spark sets numSplats to the splats rendered in the last frame: keep the total
    const total = mesh.numSplats;
    totalSplats = total;
    sceneBytes = bytes.byteLength;
    const frame = sceneFrame(mesh); // from the full scene, before the LoD tree exists
    sceneUnit = frame.unit;
    if (settings.lod) {
      ui.loadingText.textContent = "Detailstufen werden berechnet …";
      await mesh.createLodSplats();
      if (current !== mesh) return; // another scene was loaded meanwhile
    }
    const axes = qualityAxes(settings, total);
    adaptive = axes.ratios.length + axes.budgets.length > 2 ? new AdaptiveQuality(axes, optionsForTarget(params.target)) : null;
    renderer.setPixelRatio(maxRatio);
    controls.setScene(frame);
    controls.setMode(params.mode);
    const seconds = (performance.now() - loadStart) / 1000;
    info =
      `Splats: ${total.toLocaleString("de-DE")}\n` +
      `Datei: ${(bytes.byteLength / 1024 / 1024).toFixed(1)} MB\n` +
      `Ladezeit: ${seconds.toFixed(1)} s` +
      (frame.floor ? "" : "\nKein Boden erkannt: Begehung ohne Kollision");
    meter?.reset();
    ui.loading.hidden = true;
    ui.message.hidden = true;
    ui.toolbar.hidden = false;
    document.body.dataset["state"] = "ready";
    if (params.bench) {
      controls.setMode("orbit");
      controls.setLocked(true);
      ui.bench.hidden = false;
      delete ui.bench.dataset["state"];
      bench = { run: new BenchRun(frame), ratios: [Infinity, 0], levels: [Infinity, 0], budget: null };
    }
    // measurement hook (Q-7, Playwright) only with ?stats=1; numbers only, no scene content
    if (params.stats) Object.assign(window, {
      __viewer: {
        splats: total,
        loadSeconds: seconds,
        eyeHeight: frame.floor?.eyeHeight ?? null,
        floorY: frame.floor?.floorY ?? null,
        mode: () => controls.mode,
        fps: () => meter?.fps ?? null,
        position: () => camera.position.toArray(),
        direction: () => camera.getWorldDirection(new THREE.Vector3()).toArray(),
        start: () => frame.start,
        lod: settings.lod,
        budget: () => (adaptive ? adaptive.budget : settings.budget),
        level: () => adaptive?.level ?? 0,
        levels: adaptive?.levels ?? 1,
        bottleneck: () => adaptive?.bottleneck ?? null,
        pixelRatio: () => renderer.getPixelRatio(),
        renderedSplats: () => mesh.numSplats,
      },
    });
  }

  async function loadFiles(files: FileList | File[]): Promise<void> {
    const list = [...files];
    const sceneFile = list.find((f) => /\.(spz|ply|splat|ksplat|sog)$/i.test(f.name));
    const manifestFile = list.find((f) => f.name.endsWith(".json"));
    if (manifestFile) {
      try {
        renderQuality(ui.quality, JSON.parse(await manifestFile.text()));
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
  // an older model while the scan is recomputed (KAN-91), a quick preview (KAN-100)
  const note = viewerNote(params.asOf, params.state, params.preview);
  if (note) Object.assign(ui.modelAsOf, { hidden: false, textContent: note });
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
