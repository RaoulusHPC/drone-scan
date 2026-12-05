// SPDX-License-Identifier: AGPL-3.0-or-later
// Chunked, resumable upload from the phone browser (KAN-30, US-015).
import { describe, expect, it } from "vitest";
import {
  CONNECTION_STALLED,
  type ChunkSender,
  type Flight,
  type PendingUpload,
  type KeyValueStore,
  type UploadFile,
  RateMeter,
  UploadError,
  UploadPaused,
  contentRange,
  flightSummary,
  formatBytes,
  fetchSender,
  formatDuration,
  isPending,
  storageKey,
  uploadFlight,
  waitForFlight,
} from "../src/upload-client";
import { FakeUploadServer } from "./upload-server";

class MemoryStore implements KeyValueStore {
  readonly items = new Map<string, string>();
  getItem(key: string): string | null {
    return this.items.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.items.set(key, value);
  }
  removeItem(key: string): void {
    this.items.delete(key);
  }
}

function video(size: number, name = "flug1.mp4"): UploadFile & { bytes: Uint8Array } {
  const bytes = Uint8Array.from({ length: size }, (_, i) => (i * 7) % 251);
  return { name, size, lastModified: 1_733_300_000_000, bytes, slice: (a, b) => new Blob([bytes.slice(a, b)]) };
}

function fetchFor(server: FakeUploadServer): typeof fetch {
  return async (input, init) => {
    const headers: Record<string, string> = {};
    new Headers(init?.headers).forEach((v, k) => (headers[k] = v));
    const body = init?.body instanceof Blob ? new Uint8Array(await init.body.arrayBuffer()) : null;
    const answer = server.handle({ method: init?.method ?? "GET", url: String(input), headers, body });
    if (answer === "network-error") throw new TypeError("Failed to fetch");
    const text = answer.json === null ? null : JSON.stringify(answer.json);
    return new Response(text, { status: answer.status, headers: answer.headers });
  };
}

const noSleep = async (): Promise<void> => undefined;

function asFlight(result: Flight | PendingUpload): Flight {
  if ("pending" in result) throw new Error("upload is pending, expected a flight");
  return result;
}

describe("chunked upload (AC 1)", () => {
  it("sends the file in chunks with Content-Range and reports progress", async () => {
    /** Given a 25-byte file and 10-byte chunks, When it is uploaded,
     *  Then three chunks go out in order, progress rises to 100 % and the flight is returned. */
    const server = new FakeUploadServer();
    const file = video(25);
    const progress: number[] = [];

    const flight = await uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchFor(server),
      store: new MemoryStore(),
      chunkBytes: 10,
      onProgress: (p) => progress.push(p.sent),
    });

    expect(server.chunkLog).toEqual(["0-9/25", "10-19/25", "20-24/25"]);
    expect(progress).toEqual([0, 10, 20, 25]);
    expect(asFlight(flight).id).toBe("f01");
    expect(asFlight(flight).source_name).toBe("flug1.mp4");
  });

  it("retries a dropped chunk and continues from the offset the server reports", async () => {
    /** Given a connection that drops twice (once after 4 of 10 bytes),
     *  When the upload runs, Then it retries with backoff, resyncs the offset and completes. */
    const server = new FakeUploadServer();
    server.failNext = ["drop", 4];
    const retries: number[] = [];
    const delays: number[] = [];

    await uploadFlight({
      scanId: "wohnung-eg",
      file: video(25),
      fetch: fetchFor(server),
      store: new MemoryStore(),
      chunkBytes: 10,
      retryDelaysMs: [100, 200],
      sleep: async (ms) => void delays.push(ms),
      onRetry: (attempt) => retries.push(attempt),
    });

    expect(server.chunkLog).toEqual(["0-9/25", "0-9/25", "4-13/25", "14-23/25", "24-24/25"]);
    expect(retries).toEqual([1, 2]);
    expect(delays).toEqual([100, 200]);
  });

  it("gives up after the last retry and keeps the upload for a later resume", async () => {
    /** Given a server that never answers, When all retries fail,
     *  Then a network UploadError (retryable) is thrown and the upload id stays stored. */
    const server = new FakeUploadServer();
    server.failNext = ["drop", "drop", "drop"];
    const store = new MemoryStore();
    const file = video(25);

    const run = uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchFor(server),
      store,
      chunkBytes: 10,
      retryDelaysMs: [1, 1],
      sleep: noSleep,
    });

    await expect(run).rejects.toMatchObject({ retryable: true, code: null });
    expect(store.getItem(storageKey("wohnung-eg", file))).toMatch(/^[a-z0-9-]{8,64}$/);
  });

  it("resumes a stored upload at the server offset after a reload", async () => {
    /** Given an upload interrupted after 10 bytes (id in localStorage),
     *  When the same file is uploaded again, Then it continues at byte 10 and clears the id. */
    const server = new FakeUploadServer();
    const store = new MemoryStore();
    const file = video(25);
    const controller = new AbortController();
    const first = uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchFor(server),
      store,
      chunkBytes: 10,
      signal: controller.signal,
      onProgress: (p) => p.sent >= 10 && controller.abort(),
    });
    await expect(first).rejects.toBeInstanceOf(UploadPaused);
    server.chunkLog.length = 0;
    const resumed: number[] = [];

    const flight = await uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchFor(server),
      store,
      chunkBytes: 10,
      onResume: (offset) => resumed.push(offset),
    });

    expect(resumed).toEqual([10]);
    expect(server.chunkLog).toEqual(["10-19/25", "20-24/25"]);
    expect(asFlight(flight).id).toBe("f01");
    expect(store.items.size).toBe(0);
  });

  it("starts over when the server no longer knows the stored upload", async () => {
    /** Given a stored id the server has removed (stale), When uploading, Then it starts at 0. */
    const server = new FakeUploadServer();
    const store = new MemoryStore();
    const file = video(15);
    store.setItem(storageKey("wohnung-eg", file), "abcdef12-gone");

    await uploadFlight({ scanId: "wohnung-eg", file, fetch: fetchFor(server), store, chunkBytes: 10 });

    expect(server.chunkLog).toEqual(["0-9/15", "10-14/15"]);
  });

  it("follows Upload-Offset after a 409 offset mismatch", async () => {
    /** Given the server already holds 10 bytes the client does not know about,
     *  When the client sends from 0, Then it jumps to the reported offset. */
    const server = new FakeUploadServer();
    const store = new MemoryStore();
    const file = video(25);
    store.setItem(storageKey("wohnung-eg", file), "abcdef12-known");
    server.parts.set("abcdef12-known", { scanId: "wohnung-eg", filename: "flug1.mp4", total: 25, size: 10 });
    let statusCalls = 0;
    const base = fetchFor(server);
    const fetchWithoutStatus: typeof fetch = (input, init) => {
      if (String(input).includes("/uploads/") && statusCalls++ === 0) {
        return Promise.resolve(new Response(null, { status: 503 }));
      }
      return base(input, init);
    };

    await uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchWithoutStatus,
      store,
      chunkBytes: 10,
      sleep: noSleep,
    });

    expect(server.chunkLog).toEqual(["0-9/25", "10-19/25", "20-24/25"]);
  });

  it("stops with cause and hints on a server error", async () => {
    /** Given a scan with a running job, When a chunk is refused with 409 job_conflict,
     *  Then an UploadError carries code, cause and hints and is not retried. */
    const conflict: typeof fetch = async () =>
      new Response(JSON.stringify({ code: "server.job_conflict", cause: "Job läuft.", hints: ["Abhilfe: warten."] }), {
        status: 409,
      });

    const run = uploadFlight({ scanId: "s", file: video(5), fetch: conflict, store: new MemoryStore() });

    await expect(run).rejects.toBeInstanceOf(UploadError);
    await expect(run).rejects.toMatchObject({
      code: "server.job_conflict",
      message: "Job läuft.",
      hints: ["Abhilfe: warten."],
      retryable: false,
    });
  });

  it("takes the flight from the status when the final answer got lost", async () => {
    /** Given a server that stores the flight but whose 201 never arrives,
     *  When the client retries, Then it learns the flight from the status and sends nothing again. */
    const server = new FakeUploadServer();
    server.loseFinalAnswer = true;
    const store = new MemoryStore();

    const flight = await uploadFlight({
      scanId: "wohnung-eg",
      file: video(15),
      fetch: fetchFor(server),
      store,
      chunkBytes: 10,
      sleep: noSleep,
    });

    expect(asFlight(flight).id).toBe("f01");
    expect(server.flights).toHaveLength(1);
    expect(server.chunkLog).toEqual(["0-9/15", "10-14/15"]);
    expect(store.items.size).toBe(0);
  });

  it("forgets the upload when the server refuses the video as invalid", async () => {
    /** Given a finished upload the server rejects (no video), When the error arrives,
     *  Then the stored id is removed so a new attempt does not try to resume. */
    const invalid: typeof fetch = async () =>
      new Response(JSON.stringify({ code: "capture.scan_invalid", cause: "Kein Video.", hints: [] }), { status: 422 });
    const store = new MemoryStore();

    await expect(uploadFlight({ scanId: "s", file: video(5), fetch: invalid, store })).rejects.toMatchObject({
      code: "capture.scan_invalid",
    });
    expect(store.items.size).toBe(0);
  });

  it("refuses an empty file before contacting the server", async () => {
    const run = uploadFlight({ scanId: "s", file: video(0), fetch: fetchFor(new FakeUploadServer()), store: new MemoryStore() });
    await expect(run).rejects.toThrow(/leer.*Abhilfe/);
  });

  it("handles offsets beyond 4 GiB", () => {
    /** Given a 4.5 GiB file, When the last chunk's range is built, Then no 32-bit overflow occurs. */
    const total = 4.5 * 1024 ** 3;
    expect(contentRange(total - 100, total, total)).toBe("bytes 4831838108-4831838207/4831838208");
  });
});

/** Sender over the fake server that reports the body in ``steps`` progress events. */
function steppingSender(server: FakeUploadServer, steps: number): ChunkSender {
  const send = fetchSender(fetchFor(server));
  return async (request) => {
    for (let i = 1; i < steps; i++) request.onUploadProgress(Math.floor((request.body.size * i) / steps));
    return send(request);
  };
}

/** Sender whose first ``hangs`` requests send ``loaded`` bytes and then nothing (until aborted). */
function hangingSender(server: FakeUploadServer, hangs: number, loaded = 3): ChunkSender {
  const send = fetchSender(fetchFor(server));
  let left = hangs;
  return (request) => {
    if (left-- <= 0) return send(request);
    request.onUploadProgress(loaded);
    return new Promise((_, reject) =>
      request.signal.addEventListener("abort", () => reject(new TypeError("aborted")), { once: true }),
    );
  };
}

describe("hanging connections (KAN-85)", () => {
  it("keeps a slow fetch chunk without progress events alive", async () => {
    /** Given the default fetch sender (no progress within a chunk), a stall limit of 20 ms and
     *  a chunk that takes 60 ms to send, When the upload runs, Then it is not aborted. */
    const server = new FakeUploadServer();
    const http = fetchFor(server);
    const slow: typeof fetch = async (input, init) => {
      if (init?.method === "POST") await new Promise((resolve) => setTimeout(resolve, 60));
      return http(input, init);
    };
    const retries: number[] = [];

    await uploadFlight({
      scanId: "wohnung-eg",
      file: video(10),
      fetch: slow,
      store: new MemoryStore(),
      stallMs: 20,
      onRetry: (attempt) => retries.push(attempt),
    });

    expect(retries).toEqual([]);
  });

  it("marks a server 408 server.upload_stalled as stalled", () => {
    expect(new UploadError("x", "server.upload_stalled", [], true).stalled).toBe(true);
    expect(new UploadError("x", null, [], true).stalled).toBe(false);
  });

  it("reports progress within a chunk, not only after it (AC 3)", async () => {
    /** Given one 20-byte chunk sent with progress events at 5, 10 and 15 bytes,
     *  When it is uploaded, Then onProgress sees the bytes within the chunk. */
    const server = new FakeUploadServer();
    const progress: number[] = [];

    await uploadFlight({
      scanId: "wohnung-eg",
      file: video(20),
      fetch: fetchFor(server),
      sendChunk: steppingSender(server, 4),
      store: new MemoryStore(),
      onProgress: (p) => progress.push(p.sent),
    });

    expect(progress).toEqual([0, 5, 10, 15, 20]);
  });

  it("aborts a chunk without progress and retries it (AC 3, AC 4)", async () => {
    /** Given a chunk request that sends 3 bytes and then hangs, and a stall limit of 30 ms,
     *  When the upload runs, Then the request is aborted, retried with the stalled reason
     *  and the upload completes. */
    const server = new FakeUploadServer();
    const reasons: string[] = [];
    const stalledFlags: boolean[] = [];

    const flight = await uploadFlight({
      scanId: "wohnung-eg",
      file: video(25),
      fetch: fetchFor(server),
      sendChunk: hangingSender(server, 1),
      store: new MemoryStore(),
      chunkBytes: 10,
      stallMs: 30,
      sleep: noSleep,
      onRetry: (_, __, failure) => (reasons.push(failure.message), stalledFlags.push(failure.stalled)),
    });

    expect(reasons).toEqual([CONNECTION_STALLED]);
    expect(stalledFlags).toEqual([true]);
    expect(server.chunkLog).toEqual(["0-9/25", "10-19/25", "20-24/25"]);
    expect(asFlight(flight).id).toBe("f01");
  });

  it("does not wait forever for the offset query of a resumed upload (AC 3)", async () => {
    /** Given a stored upload id and a server whose status answer never comes,
     *  When the upload starts, Then the query is given up after the stall limit and the upload
     *  continues from the offset the chunk answer reports. */
    const server = new FakeUploadServer();
    const store = new MemoryStore();
    const file = video(25);
    store.setItem(storageKey("wohnung-eg", file), "0f8c2a4e-5b1d-4c3e-9a7f-1234567890ab");
    const http = fetchFor(server);
    const hangingStatus: typeof fetch = (input, init) =>
      String(input).includes("/uploads/")
        ? new Promise((_, reject) =>
            init?.signal?.addEventListener("abort", () => reject(new TypeError("aborted")), { once: true }),
          )
        : http(input, init);

    const flight = await uploadFlight({ scanId: "wohnung-eg", file, fetch: hangingStatus, store, chunkBytes: 10, stallMs: 30 });

    expect(asFlight(flight).id).toBe("f01");
  });

  it("does not abort while the server processes a completely sent chunk", async () => {
    /** Given a stall limit of 20 ms and a server that answers 60 ms after the whole body arrived
     *  (import of the last chunk), When the upload runs, Then no retry happens. */
    const server = new FakeUploadServer();
    const send = fetchSender(fetchFor(server));
    const slowAnswer: ChunkSender = async (request) => {
      request.onUploadProgress(request.body.size);
      await new Promise((resolve) => setTimeout(resolve, 60));
      return send(request);
    };
    const retries: number[] = [];

    await uploadFlight({
      scanId: "wohnung-eg",
      file: video(10),
      fetch: fetchFor(server),
      sendChunk: slowAnswer,
      store: new MemoryStore(),
      stallMs: 20,
      onRetry: (attempt) => retries.push(attempt),
    });

    expect(retries).toEqual([]);
  });
});

describe("upload during a running job (KAN-90)", () => {
  it("resolves pending while the scan's job runs and keeps the upload id (AC 2)", async () => {
    /** Given a scan with a running job, When a file is uploaded into it,
     *  Then all chunks are stored, the result is pending and the id stays for the follow-up. */
    const server = new FakeUploadServer();
    server.busyScans.add("wohnung-eg");
    const store = new MemoryStore();
    const file = video(25);
    const progress: number[] = [];

    const result = await uploadFlight({
      scanId: "wohnung-eg",
      file,
      fetch: fetchFor(server),
      store,
      chunkBytes: 10,
      onProgress: (p) => progress.push(p.sent),
    });

    expect(isPending(result)).toBe(true);
    expect(progress.at(-1)).toBe(25);
    expect(server.flights).toEqual([]);
    expect(store.getItem(storageKey("wohnung-eg", file))).toBe((result as PendingUpload).uploadId);
  });

  it("follows a pending upload until the flight is added after the job (AC 2)", async () => {
    /** Given a pending upload, When the job ends during the status polling,
     *  Then waitForFlight resolves with the new flight. */
    const server = new FakeUploadServer();
    server.busyScans.add("wohnung-eg");
    const http = fetchFor(server);
    const result = await uploadFlight({ scanId: "wohnung-eg", file: video(25), fetch: http, store: new MemoryStore() });
    let polls = 0;

    const flight = await waitForFlight({
      scanId: "wohnung-eg",
      uploadId: (result as PendingUpload).uploadId,
      fetch: http,
      sleep: async () => {
        polls += 1;
        if (polls === 2) server.finishJob("wohnung-eg");
      },
    });

    expect(polls).toBe(2);
    expect(flight.id).toBe("f01");
  });

  it("recognises a pending upload when the same file is chosen again (AC 2)", async () => {
    /** Given a pending upload whose id is stored (page reloaded), When the file is uploaded again,
     *  Then no chunk is sent and the result is pending at once. */
    const server = new FakeUploadServer();
    server.busyScans.add("wohnung-eg");
    const store = new MemoryStore();
    const file = video(25);
    await uploadFlight({ scanId: "wohnung-eg", file, fetch: fetchFor(server), store });
    server.chunkLog.length = 0;

    const again = await uploadFlight({ scanId: "wohnung-eg", file, fetch: fetchFor(server), store });

    expect(isPending(again)).toBe(true);
    expect(server.chunkLog).toEqual([]);
  });

  it("reports a failed import of a pending upload with cause and hints (AC 4)", async () => {
    const failed: typeof fetch = async () =>
      new Response(
        JSON.stringify({
          upload_id: "u",
          filename: "flug1.mp4",
          offset: 25,
          total: 25,
          pending: false,
          flight: null,
          error: { code: "capture.scan_invalid", cause: "Kein Video.", hints: ["Abhilfe: anderes Video."] },
        }),
        { status: 200 },
      );

    const run = waitForFlight({ scanId: "s", uploadId: "u", fetch: failed, sleep: noSleep });

    await expect(run).rejects.toMatchObject({ code: "capture.scan_invalid", hints: ["Abhilfe: anderes Video."] });
  });

  it("uploads into another scan normally while one scan is busy (AC 1)", async () => {
    const server = new FakeUploadServer();
    server.busyScans.add("wohnung-eg");

    const result = await uploadFlight({ scanId: "haus-og", file: video(25), fetch: fetchFor(server), store: new MemoryStore() });

    expect(asFlight(result).id).toBe("f01");
  });
});

describe("progress display (AC 1)", () => {
  it("measures throughput over a sliding window and estimates the remaining time", () => {
    const meter = new RateMeter(10_000);
    meter.add(0, 0);
    meter.add(4_000, 40 * 1024 ** 2);
    expect(meter.bytesPerSecond()).toBeCloseTo(10 * 1024 ** 2);
    expect(meter.etaSeconds(100 * 1024 ** 2)).toBeCloseTo(10);
    meter.add(20_000, 80 * 1024 ** 2); // the first samples leave the window
    expect(meter.bytesPerSecond()).toBeCloseTo((40 * 1024 ** 2) / 16);
  });

  it("formats sizes, durations and flights in German", () => {
    expect(formatBytes(512 * 1024)).toBe("0,5 MB");
    expect(formatBytes(4.5 * 1024 ** 3)).toBe("4,50 GB");
    expect(formatDuration(42)).toBe("42 s");
    expect(formatDuration(200)).toBe("3 min 20 s");
    expect(formatDuration(3_900)).toBe("1 h 05 min");
    expect(formatDuration(Number.NaN)).toBe("–");
    expect(
      flightSummary({
        id: "f01",
        source_name: "flug1.mp4",
        display_width: 3840,
        display_height: 2160,
        fps: 29.97,
        duration_s: 133.4,
        codec: "h264",
      }),
    ).toBe("f01 · flug1.mp4 · 3840 × 2160 · 29,97 fps · 2:13 min · h264");
  });

  it("keys the stored upload by scan, name, size and modification time", () => {
    const file = video(25);
    expect(storageKey("wohnung-eg", file)).toBe("dronescan.upload:wohnung-eg:flug1.mp4:25:1733300000000");
    expect(storageKey("wohnung-og", file)).not.toBe(storageKey("wohnung-eg", file));
  });
});
