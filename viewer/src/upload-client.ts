// SPDX-License-Identifier: AGPL-3.0-or-later
// Chunked, resumable flight upload against the local API (KAN-30). Protocol: every chunk is a
// POST /api/scans/{id}/flights with the headers Upload-Id and Content-Range; the server answers
// 202 with the stored offset and 201 with the flight after the last chunk. After an interruption
// GET /api/scans/{id}/uploads/{upload_id} tells where to continue. The upload id lives in
// localStorage, so choosing the same file again after a reload resumes the upload.
// Chunks go out over XMLHttpRequest (progress within a chunk); a request without progress for
// STALL_MS is aborted and retried, so a hanging connection never blocks the upload (KAN-85).
// While a job of the scan runs, the server keeps a complete upload pending and adds the flight
// after the job (KAN-90): uploadFlight then resolves with a PendingUpload, waitForFlight follows it.

/** 8 MiB: small enough for slow phone uplinks, large enough for few requests (4 GiB = 512). */
export const CHUNK_BYTES = 8 * 1024 * 1024;
/** Waits before the automatic retries after a network error; afterwards the upload pauses. */
export const RETRY_DELAYS_MS: readonly number[] = [1_000, 2_000, 5_000, 10_000, 20_000, 30_000];
const RETRYABLE_STATUS = new Set([408, 502, 503, 504]);
/** Interval of the status query while a pending upload waits for the running job. */
export const PENDING_POLL_MS = 5_000;
/** No upload progress (or no answer to the status query) for this long: the request hangs. */
export const STALL_MS = 15_000;

export const EMPTY_FILE = "Die gewählte Datei ist leer. Abhilfe: eine andere Videodatei wählen.";
export const CONNECTION_LOST =
  "Die Verbindung zum Server ist unterbrochen. Abhilfe: WLAN prüfen und „Fortsetzen“ tippen; " +
  "bereits übertragene Teile bleiben erhalten.";

export const CONNECTION_STALLED =
  `Seit ${STALL_MS / 1000} s kommen keine Daten beim Server an. Abhilfe: WLAN prüfen; der Upload wird ` +
  "automatisch neu versucht, bereits übertragene Teile bleiben erhalten.";

export interface UploadFile {
  readonly name: string;
  readonly size: number;
  readonly lastModified: number;
  slice(start: number, end: number): Blob;
}

export interface KeyValueStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export interface Flight {
  id: string;
  source_name: string;
  display_width: number;
  display_height: number;
  fps: number;
  duration_s: number;
  codec: string;
}

/** All bytes are on the server; the flight is added after the scan's running job (KAN-90). */
export interface PendingUpload {
  pending: true;
  uploadId: string;
}

export function isPending(result: Flight | PendingUpload): result is PendingUpload {
  return "pending" in result && result.pending;
}

interface StatusAnswer {
  offset: number;
  total: number;
  flight?: Flight | null;
  pending?: boolean;
  error?: { code: string; cause: string; hints: string[] } | null;
}

export interface UploadProgress {
  sent: number;
  total: number;
}

/** One chunk POST; ``onUploadProgress`` gets the bytes of ``body`` sent so far. */
export interface ChunkRequest {
  url: string;
  headers: Record<string, string>;
  body: Blob;
  signal: AbortSignal;
  onUploadProgress: (loaded: number) => void;
}

export type ChunkSender = (request: ChunkRequest) => Promise<Response>;

export interface UploadOptions {
  scanId: string;
  file: UploadFile;
  fetch: typeof fetch;
  /** Sends the chunks; default: ``fetch``. It reports no progress within a chunk, so the stall
   *  watch then only covers the status query (a slow uplink must not abort every chunk). */
  sendChunk?: ChunkSender;
  store: KeyValueStore;
  chunkBytes?: number;
  /** A request without progress for this long is aborted and retried (default STALL_MS). */
  stallMs?: number;
  retryDelaysMs?: readonly number[];
  signal?: AbortSignal;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
  newId?: () => string;
  onProgress?: (progress: UploadProgress) => void;
  /** An earlier upload of this file is continued at ``offset`` bytes. */
  onResume?: (offset: number) => void;
  /** Network error ``failure``: retry ``attempt`` follows after ``delayMs``. */
  onRetry?: (attempt: number, delayMs: number, failure: UploadError) => void;
}

/** Refused upload: ``code``/``hints`` from the server (null code: network or HTTP error). */
export class UploadError extends Error {
  constructor(
    message: string,
    readonly code: string | null,
    readonly hints: readonly string[],
    readonly retryable: boolean,
    /** No progress for STALL_MS (client) or 408 server.upload_stalled: a hanging connection. */
    readonly stalled = code === "server.upload_stalled",
  ) {
    super(message);
    this.name = "UploadError";
  }
}

/** The caller aborted (pause button); the upload can be resumed. */
export class UploadPaused extends Error {
  constructor() {
    super("Upload pausiert.");
    this.name = "UploadPaused";
  }
}

export function storageKey(scanId: string, file: UploadFile): string {
  return `dronescan.upload:${scanId}:${file.name}:${file.size}:${file.lastModified}`;
}

/** ``Content-Range`` of the bytes ``[first, end)`` of a ``total``-byte file. */
export function contentRange(first: number, end: number, total: number): string {
  return `bytes ${first}-${end - 1}/${total}`;
}

/** ``fetch`` as ChunkSender: reports progress only once the whole chunk is sent. */
export function fetchSender(http: typeof fetch): ChunkSender {
  return async ({ url, headers, body, signal, onUploadProgress }) => {
    const response = await http(url, { method: "POST", headers, body, signal });
    onUploadProgress(body.size);
    return response;
  };
}

/** XMLHttpRequest as ChunkSender: unlike fetch it reports upload progress within a chunk. */
export function xhrSender(): ChunkSender {
  return ({ url, headers, body, signal, onUploadProgress }) =>
    new Promise<Response>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const abort = (): void => xhr.abort();
      xhr.open("POST", url);
      for (const [name, value] of Object.entries(headers)) xhr.setRequestHeader(name, value);
      xhr.upload.onprogress = (event) => onUploadProgress(event.loaded);
      xhr.upload.onload = () => onUploadProgress(body.size);
      xhr.onload = () => {
        signal.removeEventListener("abort", abort);
        const responseHeaders = new Headers();
        for (const line of xhr.getAllResponseHeaders().trim().split(/[\r\n]+/)) {
          const colon = line.indexOf(":");
          if (colon > 0) responseHeaders.append(line.slice(0, colon).trim(), line.slice(colon + 1).trim());
        }
        const text = xhr.status === 204 ? null : xhr.responseText;
        resolve(new Response(text, { status: xhr.status, headers: responseHeaders }));
      };
      xhr.onerror = xhr.onabort = xhr.ontimeout = () => {
        signal.removeEventListener("abort", abort);
        reject(new TypeError("Failed to send chunk"));
      };
      if (signal.aborted) return reject(new TypeError("aborted"));
      signal.addEventListener("abort", abort, { once: true });
      xhr.send(body);
    });
}

/** Abort signal of one request: follows ``outer`` and fires after ``ms`` without ``kick()``. */
class Watchdog {
  private readonly controller = new AbortController();
  private timer: ReturnType<typeof setTimeout> | undefined;
  private stopped = false;
  private readonly follow = (): void => this.controller.abort();
  stalled = false;

  /** ``ms`` null: no time limit, only ``outer`` aborts. */
  constructor(
    private readonly ms: number | null,
    private readonly outer?: AbortSignal,
  ) {
    if (outer?.aborted) this.controller.abort();
    outer?.addEventListener("abort", this.follow, { once: true });
    this.kick();
  }

  get signal(): AbortSignal {
    return this.controller.signal;
  }

  kick(): void {
    clearTimeout(this.timer);
    if (this.ms === null || this.stopped) return;
    this.timer = setTimeout(() => {
      this.stalled = true;
      this.controller.abort();
    }, this.ms);
  }

  /** The request needs no watch any more (body sent: the server may take long to answer). */
  stop(): void {
    this.stopped = true;
    clearTimeout(this.timer);
    this.outer?.removeEventListener("abort", this.follow);
  }
}

function defaultId(): string {
  return crypto.randomUUID().toLowerCase();
}

function defaultSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => (clearTimeout(timer), resolve()), { once: true });
  });
}

/** UploadError from an error answer ``{code, cause, hints}`` (or a generic HTTP text). */
export async function apiError(response: Response): Promise<UploadError> {
  const retryable = RETRYABLE_STATUS.has(response.status);
  try {
    const body = (await response.json()) as { code?: unknown; cause?: unknown; hints?: unknown };
    if (typeof body.code === "string" && typeof body.cause === "string") {
      const hints = Array.isArray(body.hints) ? body.hints.filter((h): h is string => typeof h === "string") : [];
      return new UploadError(body.cause, body.code, hints, retryable);
    }
  } catch {
    // not JSON: proxy or server down
  }
  return new UploadError(
    `Der Server antwortet mit HTTP ${response.status}. Abhilfe: prüfen, ob drone-scan serve läuft, und erneut versuchen.`,
    null,
    [],
    retryable,
  );
}

/** Upload ``file`` into scan ``scanId``; resolves with the new flight, or with a PendingUpload
 *  while a job of the scan runs (the upload id stays stored until waitForFlight sees the flight). */
export async function uploadFlight(options: UploadOptions): Promise<Flight | PendingUpload> {
  const { scanId, file, store, signal } = options;
  const chunkBytes = options.chunkBytes ?? CHUNK_BYTES;
  const delays = options.retryDelaysMs ?? RETRY_DELAYS_MS;
  const sleep = options.sleep ?? defaultSleep;
  const stallMs = options.stallMs ?? STALL_MS;
  const http = options.fetch;
  const send = options.sendChunk ?? fetchSender(http);
  if (file.size === 0) throw new UploadError(EMPTY_FILE, null, [], false);

  const key = storageKey(scanId, file);
  const scanPath = `/api/scans/${encodeURIComponent(scanId)}`;
  const stored = store.getItem(key);
  const uploadId = stored ?? (options.newId ?? defaultId)();
  if (!stored) store.setItem(key, uploadId);
  const statusUrl = `${scanPath}/uploads/${encodeURIComponent(uploadId)}`;
  const chunkUrl = `${scanPath}/flights?filename=${encodeURIComponent(file.name)}`;

  /** The flight once the upload is complete (its final answer may have been lost). */
  let finished: Flight | null = null;
  /** All bytes stored, the flight follows after the scan's running job (KAN-90). */
  let pending = false;
  /** Adding the pending upload failed on the server. */
  let failed: UploadError | null = null;
  /** Stored offset on the server; 0 if it does not know the upload (or cannot answer now). */
  const serverOffset = async (): Promise<number> => {
    const watchdog = new Watchdog(stallMs, signal); // a hanging answer must not block (KAN-85)
    try {
      const response = await http(statusUrl, { signal: watchdog.signal });
      if (!response.ok) return 0;
      const status = (await response.json()) as StatusAnswer;
      if (status.total !== file.size) return 0;
      finished = status.flight ?? null;
      pending = status.pending ?? false;
      if (status.error) failed = new UploadError(status.error.cause, status.error.code, status.error.hints, false);
      return status.offset;
    } catch {
      if (signal?.aborted) throw new UploadPaused();
      return 0;
    } finally {
      watchdog.stop();
    }
  };
  const done = (flight: Flight): Flight => {
    store.removeItem(key);
    options.onProgress?.({ sent: file.size, total: file.size });
    return flight;
  };
  /** The upload's outcome if the last status query knew it already. */
  const known = (): Flight | PendingUpload | null => {
    if (failed) {
      store.removeItem(key); // a new attempt must start from scratch
      throw failed;
    }
    if (finished) return done(finished);
    if (pending) {
      options.onProgress?.({ sent: file.size, total: file.size });
      return { pending: true, uploadId };
    }
    return null;
  };

  let offset = stored ? await serverOffset() : 0;
  const before = known();
  if (before) return before;
  if (offset > 0) options.onResume?.(offset);
  options.onProgress?.({ sent: offset, total: file.size });
  let failures = 0;

  for (;;) {
    if (signal?.aborted) throw new UploadPaused();
    if (offset >= file.size) {
      // all bytes are stored, but the server has not answered with the outcome yet (its
      // import still runs, or the answer was lost): ask again after a pause
      if (failures >= delays.length) throw new UploadError(CONNECTION_LOST, null, [], true);
      await sleep(delays[failures++] ?? 0, signal);
      if (signal?.aborted) throw new UploadPaused();
      offset = await serverOffset();
      const outcome = known();
      if (outcome) return outcome;
      continue;
    }
    const end = Math.min(offset + chunkBytes, file.size);
    let response: Response | null = null;
    let failure: UploadError | null = null;
    const body = file.slice(offset, end);
    const watchdog = new Watchdog(options.sendChunk ? stallMs : null, signal);
    const start = offset;
    try {
      response = await send({
        url: chunkUrl,
        headers: {
          "Content-Type": "application/octet-stream",
          "Upload-Id": uploadId,
          "Content-Range": contentRange(offset, end, file.size),
        },
        body,
        signal: watchdog.signal,
        onUploadProgress: (loaded) => {
          if (loaded >= body.size) watchdog.stop();
          else watchdog.kick();
          if (loaded > 0 && loaded < body.size) options.onProgress?.({ sent: start + loaded, total: file.size });
        },
      });
    } catch {
      if (signal?.aborted) throw new UploadPaused();
      failure = watchdog.stalled
        ? new UploadError(CONNECTION_STALLED, null, [], true, true)
        : new UploadError(CONNECTION_LOST, null, [], true);
    } finally {
      watchdog.stop();
    }

    if (response?.status === 201) return done((await response.json()) as Flight);
    if (response?.status === 202) {
      const answer = (await response.json()) as StatusAnswer;
      if (answer.pending) {
        options.onProgress?.({ sent: file.size, total: file.size });
        return { pending: true, uploadId };
      }
      offset = answer.offset;
      failures = 0;
      options.onProgress?.({ sent: offset, total: file.size });
      continue;
    }
    if (response?.status === 409) {
      const header = response.headers.get("Upload-Offset");
      const error = await apiError(response);
      if (error.code === "server.upload_offset_mismatch") {
        offset = header !== null && /^\d+$/.test(header) ? Number(header) : await serverOffset();
        const outcome = known();
        if (outcome) return outcome;
        options.onProgress?.({ sent: offset, total: file.size });
        continue;
      }
      throw error;
    }
    if (response) failure = await apiError(response);
    // the server discarded the invalid video: a new attempt must start from scratch
    if (failure?.code === "capture.scan_invalid") store.removeItem(key);
    if (!failure?.retryable) throw failure ?? new UploadError(CONNECTION_LOST, null, [], true);
    if (failures >= delays.length) throw failure;
    const delay = delays[failures] ?? 0;
    failures += 1;
    options.onRetry?.(failures, delay, failure);
    await sleep(delay, signal);
    if (signal?.aborted) throw new UploadPaused();
    offset = await serverOffset(); // bytes of the failed chunk may have been stored
    const outcome = known();
    if (outcome) return outcome;
    options.onProgress?.({ sent: offset, total: file.size });
  }
}

export interface FollowOptions {
  scanId: string;
  uploadId: string;
  fetch: typeof fetch;
  intervalMs?: number;
  signal?: AbortSignal;
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
}

/** Wait until a pending upload is added as a flight (after the scan's running job, KAN-90).
 *  Network errors are retried; a failed import throws its UploadError. */
export async function waitForFlight(options: FollowOptions): Promise<Flight> {
  const { signal } = options;
  const sleep = options.sleep ?? defaultSleep;
  const url = `/api/scans/${encodeURIComponent(options.scanId)}/uploads/${encodeURIComponent(options.uploadId)}`;
  for (;;) {
    if (signal?.aborted) throw new UploadPaused();
    let response: Response | null = null;
    try {
      response = await options.fetch(url, { signal: signal ?? null });
    } catch {
      if (signal?.aborted) throw new UploadPaused();
    }
    if (response?.ok) {
      const status = (await response.json()) as StatusAnswer;
      if (status.flight) return status.flight;
      if (status.error) throw new UploadError(status.error.cause, status.error.code, status.error.hints, false);
    } else if (response && response.status !== 503 && response.status !== 502) {
      throw await apiError(response); // e.g. 404: discarded or the scan was deleted
    }
    await sleep(options.intervalMs ?? PENDING_POLL_MS, signal);
  }
}

/** Throughput over the last ``windowMs`` (one older sample anchors the window). */
export class RateMeter {
  private samples: [number, number][] = [];

  constructor(private readonly windowMs: number) {}

  add(timeMs: number, sent: number): void {
    this.samples.push([timeMs, sent]);
    const cutoff = timeMs - this.windowMs;
    while (this.samples.length > 2 && (this.samples[1]?.[0] ?? timeMs) <= cutoff) this.samples.shift();
  }

  reset(): void {
    this.samples = [];
  }

  bytesPerSecond(): number | null {
    const first = this.samples[0];
    const last = this.samples[this.samples.length - 1];
    if (!first || !last || last[0] <= first[0]) return null;
    return ((last[1] - first[1]) * 1000) / (last[0] - first[0]);
  }

  etaSeconds(remaining: number): number | null {
    const rate = this.bytesPerSecond();
    return rate && rate > 0 ? remaining / rate : null;
  }
}

const MB = 1024 * 1024;
const GB = 1024 * MB;

function decimal(value: number, digits: number): string {
  return value.toLocaleString("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export function formatBytes(bytes: number): string {
  return bytes >= GB ? `${decimal(bytes / GB, 2)} GB` : `${decimal(bytes / MB, 1)} MB`;
}

export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "–";
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")} min`;
}

/** One line per flight: id, file, resolution, fps, duration, codec. */
export function flightSummary(flight: Flight): string {
  const minutes = Math.floor(flight.duration_s / 60);
  const seconds = String(Math.floor(flight.duration_s % 60)).padStart(2, "0");
  const fps = flight.fps.toLocaleString("de-DE", { maximumFractionDigits: 2 });
  return [
    flight.id,
    flight.source_name,
    `${flight.display_width} × ${flight.display_height}`,
    `${fps} fps`,
    `${minutes}:${seconds} min`,
    flight.codec,
  ].join(" · ");
}
