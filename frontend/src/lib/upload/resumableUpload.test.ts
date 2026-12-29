import { describe, expect, it, vi } from 'vitest';
import { ApiError, type AssetOut } from '../api/client';
import {
  PutFailure,
  ResumableUpload,
  fingerprint,
  type PartTransport,
  type PartUrl,
  type ResumeStore,
  type UploadApi,
  type UploadProgress,
  type UploadState,
} from './resumableUpload';
import { DEFAULT_LIMITS } from './uploadErrors';

const SHA = 'a'.repeat(64);
const PART = 10;

const apiError = (code: string, status: number, details?: Record<string, unknown>) =>
  new ApiError({ code, message: `server says ${code}`, fix: 'server fix', status, details });

/** A fake of the upload API and of the object store behind it: it keeps the parts it was sent, like S3 does. */
class FakeServer {
  stored = new Map<number, number>();
  status: UploadState['status'] = 'uploading';
  deduplicated = false;
  calls: string[] = [];
  startBodies: unknown[] = [];
  urlRequests: number[] = [];
  puts: { part: number; url: string; size: number; headers: Record<string, string> }[] = [];
  failStart: ApiError | null = null;
  failStatus: ApiError | null = null;
  completeScript: (() => Promise<void> | void)[] = [];
  statusAfterComplete: UploadState['status'] = 'complete';
  expired = new Set<string>(); // URLs that answer 403 once
  constructor(readonly size: number) {}

  state(): UploadState {
    return {
      upload_id: 'up1',
      status: this.status,
      name: 'gig.mp4',
      media_id: 'gig.mp4',
      size: this.size,
      sha256: SHA,
      part_size: PART,
      part_count: Math.ceil(this.size / PART),
      parts_uploaded: [...this.stored].map(([part_number, size]) => ({ part_number, size })),
      deduplicated: this.deduplicated,
      limits: DEFAULT_LIMITS,
    };
  }

  api: UploadApi = {
    start: async (body) => {
      this.calls.push('start');
      this.startBodies.push(body);
      if (this.failStart) throw this.failStart;
      return this.state();
    },
    status: async () => {
      this.calls.push('status');
      if (this.failStatus) throw this.failStatus;
      return this.state();
    },
    partUrls: async (_id, numbers) => {
      this.calls.push('parts');
      this.urlRequests.push(...numbers);
      return numbers.map((n): PartUrl => ({
        part_number: n,
        size: Math.min(PART, this.size - (n - 1) * PART),
        url: `https://storage.test/gig?part=${n}&sig=${this.urlRequests.length}`,
        headers: { 'Content-Length': String(PART) },
      }));
    },
    complete: async () => {
      this.calls.push('complete');
      const step = this.completeScript.shift();
      if (step) await step();
      this.status = this.statusAfterComplete;
      return this.state();
    },
    abort: async () => {
      this.calls.push('abort');
    },
    register: async (mediaId) => {
      this.calls.push(`register:${mediaId}`);
      return { id: 'asset1', path: mediaId } as unknown as AssetOut;
    },
  };
}

function memoryStore(
  initial: Record<string, string> = {},
): ResumeStore & { map: Map<string, string> } {
  const map = new Map(Object.entries(initial));
  return {
    map,
    get: (k) => map.get(k) ?? null,
    set: (k, e) => void map.set(k, e.uploadId),
    delete: (k) => void map.delete(k),
  };
}

const file = (size: number) => new File([new Uint8Array(size)], 'gig.mp4', { lastModified: 1 });

interface Rig {
  server: FakeServer;
  store: ReturnType<typeof memoryStore>;
  sleeps: number[];
  progress: UploadProgress[];
  hash: ReturnType<typeof vi.fn>;
  upload: ResumableUpload;
  clock: { t: number };
  maxInFlight: () => number;
}

function rig(
  size: number,
  transport: (server: FakeServer, track: { inflight: number; max: number }) => PartTransport['put'],
  options: { concurrency?: number; maxAttempts?: number; store?: Record<string, string> } = {},
): Rig {
  const server = new FakeServer(size);
  const store = memoryStore(options.store);
  const sleeps: number[] = [];
  const progress: UploadProgress[] = [];
  const track = { inflight: 0, max: 0 };
  const clock = { t: 0 };
  const hash = vi.fn(async (_f: File, o?: { onProgress?: (n: number) => void }) => {
    o?.onProgress?.(size);
    return SHA;
  });
  const put = transport(server, track);
  const upload = new ResumableUpload(
    file(size),
    {
      api: server.api,
      transport: {
        put: async (p, o) => {
          track.inflight += 1;
          track.max = Math.max(track.max, track.inflight);
          try {
            await put(p, o);
          } finally {
            track.inflight -= 1;
          }
        },
      },
      hash,
      store,
      now: () => clock.t,
      sleep: async (ms) => void sleeps.push(ms),
      random: () => 1,
    },
    {
      concurrency: options.concurrency,
      maxAttempts: options.maxAttempts,
      onChange: (p) => progress.push(p),
    },
  );
  return { server, store, sleeps, progress, hash, upload, clock, maxInFlight: () => track.max };
}

const partNumber = (url: string) => Number(new URL(url).searchParams.get('part'));
const okPut =
  (server: FakeServer): PartTransport['put'] =>
  async (p) => {
    const part = partNumber(p.url);
    server.puts.push({ part, url: p.url, size: p.body.size, headers: p.headers });
    server.stored.set(part, p.body.size);
  };

describe('a whole upload', () => {
  it('hashes, starts, sends every part with bounded parallelism, completes and registers', async () => {
    const r = rig(35, okPut, { concurrency: 2 });
    const asset = await r.upload.run();
    expect(asset).toMatchObject({ path: 'gig.mp4' });
    expect(r.hash).toHaveBeenCalledTimes(1);
    expect(r.server.startBodies).toEqual([{ name: 'gig.mp4', size: 35, sha256: SHA, folder: '' }]);
    expect(r.server.puts.map((p) => p.part).sort()).toEqual([1, 2, 3, 4]);
    expect(r.server.puts.map((p) => p.size).sort((a, b) => a - b)).toEqual([5, 10, 10, 10]); // the last part is the short one
    expect(r.maxInFlight()).toBeLessThanOrEqual(2);
    expect(r.server.calls.at(-2)).toBe('complete');
    expect(r.server.calls.at(-1)).toBe('register:gig.mp4');
    expect(r.upload.progress).toMatchObject({
      phase: 'done',
      loaded: 35,
      partsDone: 4,
      partCount: 4,
    });
    expect(r.store.map.size).toBe(0); // nothing left to resume
    expect(r.progress.map((p) => p.phase)).toEqual(
      expect.arrayContaining(['hashing', 'starting', 'uploading', 'finishing', 'done']),
    );
  });

  it('never sends file bytes to the API: only JSON-able arguments reach it', async () => {
    const r = rig(25, okPut);
    const seen: unknown[] = [];
    for (const name of ['start', 'status', 'partUrls', 'complete', 'abort', 'register'] as const) {
      const original = r.server.api[name] as (...a: unknown[]) => Promise<unknown>;
      (r.server.api as unknown as Record<string, unknown>)[name] = (...args: unknown[]) => {
        seen.push(...args);
        return original(...args);
      };
    }
    await r.upload.run();
    expect(seen.some((a) => a instanceof Blob || a instanceof ArrayBuffer)).toBe(false);
    // storage requests carry exactly the signed headers (the fake gives Content-Length only), nothing of ours
    expect(r.server.puts.every((p) => Object.keys(p.headers).join() === 'Content-Length')).toBe(
      true,
    );
  });

  it('reports speed and time left from the bytes stored over the last seconds', async () => {
    const r = rig(
      40,
      (server) => async (p) => {
        r.clock.t += 2_000; // each 10-byte part takes two seconds
        await okPut(server)(p, { onProgress() {}, signal: new AbortController().signal });
      },
      { concurrency: 1 },
    );
    await r.upload.run();
    const mid = r.progress.find((p) => p.phase === 'uploading' && p.partsDone === 2)!;
    expect(mid.speed).toBeCloseTo(5, 1); // 10 bytes per 2 s
    expect(mid.eta).toBe(4); // 20 bytes left
  });
});

describe('dedup', () => {
  it('sends nothing when the server already holds the file', async () => {
    const r = rig(35, okPut);
    r.server.status = 'complete';
    r.server.deduplicated = true;
    await r.upload.run();
    expect(r.server.urlRequests).toEqual([]);
    expect(r.server.puts).toEqual([]);
    expect(r.server.calls).toEqual(['start', 'register:gig.mp4']);
    expect(r.upload.progress).toMatchObject({ phase: 'done', deduplicated: true });
  });
});

describe('retries', () => {
  it('retries a failed part with growing, capped, jittered waits', async () => {
    let failures = 4;
    const r = rig(
      10,
      (server) => async (p, o) => {
        if (failures-- > 0) throw new PutFailure(failures % 2 ? 503 : 0);
        await okPut(server)(p, o);
      },
      { maxAttempts: 6 },
    );
    await r.upload.run();
    expect(r.sleeps).toEqual([1000, 2000, 4000, 8000]); // random() is 1: the top of each 50-100% window
    expect(r.server.puts).toHaveLength(1);
    expect(r.server.urlRequests).toEqual([1]); // the same URL is reused for a transient failure
  });

  it('asks for a fresh URL when storage says 403 (an expired signature)', async () => {
    let first = true;
    const r = rig(10, (server) => async (p, o) => {
      if (first) {
        first = false;
        throw new PutFailure(403);
      }
      await okPut(server)(p, o);
    });
    await r.upload.run();
    expect(r.server.urlRequests).toEqual([1, 1]);
  });

  it('fails after the last try, keeps the upload for a later resume, and says which part', async () => {
    const r = rig(
      20,
      () => async () => {
        throw new PutFailure(503);
      },
      { maxAttempts: 3, concurrency: 1 },
    );
    const error = await r.upload.run().catch((e) => e as ApiError);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ code: 'upload.part_failed', status: 503 });
    expect((error as ApiError).message).toContain('Part 1');
    expect(r.upload.progress.phase).toBe('failed');
    expect(r.store.map.get(fingerprint(file(20)))).toBe('up1'); // choosing the file again resumes it
    expect(r.server.calls).not.toContain('abort');
  });

  it('does not retry a refusal that trying again cannot fix', async () => {
    const r = rig(10, () => async () => {
      throw new PutFailure(400);
    });
    await expect(r.upload.run()).rejects.toMatchObject({ code: 'upload.part_rejected' });
    expect(r.sleeps).toEqual([]);
  });
});

describe('resume', () => {
  it('after a reload continues the remembered upload: no hashing, stored parts are skipped', async () => {
    const r = rig(35, okPut, { store: { [fingerprint(file(35))]: 'up1' } });
    r.server.stored = new Map([
      [1, 10],
      [2, 10],
    ]);
    await r.upload.run();
    expect(r.hash).not.toHaveBeenCalled();
    expect(r.server.calls[0]).toBe('status');
    expect(r.server.calls).not.toContain('start');
    expect(r.server.puts.map((p) => p.part).sort()).toEqual([3, 4]);
    expect(r.progress.some((p) => p.resumed)).toBe(true);
    expect(r.progress.find((p) => p.phase === 'uploading')!.loaded).toBe(20);
  });

  it('starts over when the remembered upload is gone from the server', async () => {
    const r = rig(10, okPut, { store: { [fingerprint(file(10))]: 'old' } });
    r.server.failStatus = apiError('upload.not_found', 404);
    await r.upload.run();
    expect(r.hash).toHaveBeenCalledTimes(1);
    expect(r.server.calls.slice(0, 2)).toEqual(['status', 'start']);
  });

  it('re-sends a part the server holds with the wrong size', async () => {
    const r = rig(20, okPut, { store: { [fingerprint(file(20))]: 'up1' } });
    r.server.stored = new Map([
      [1, 3],
      [2, 10],
    ]);
    await r.upload.run();
    expect(r.server.puts.map((p) => p.part)).toEqual([1]);
  });
});

describe('pause and resume', () => {
  it('pausing drops what is in flight; resuming re-reads the stored parts and sends only the rest', async () => {
    const release: (() => void)[] = [];
    let blockPart2 = true;
    const r = rig(
      30,
      (server) => (p, o) => {
        const part = partNumber(p.url);
        if (part === 2 && blockPart2) {
          return new Promise<void>((_, reject) => {
            o.signal.addEventListener('abort', () =>
              reject(new DOMException('aborted', 'AbortError')),
            );
            release.push(() => reject(new Error('never')));
          });
        }
        return okPut(server)(p, o);
      },
      { concurrency: 2 },
    );
    const done = r.upload.run();
    await vi.waitFor(() => expect(r.server.stored.has(1)).toBe(true));
    await vi.waitFor(() => expect(release).toHaveLength(1));
    r.upload.pause();
    await vi.waitFor(() => expect(r.upload.progress.phase).toBe('paused'));
    expect(r.upload.progress.speed).toBe(0);
    blockPart2 = false;
    r.upload.resume();
    await done;
    expect(r.server.calls.filter((c) => c === 'status')).toHaveLength(1); // re-read once after the pause
    expect(r.server.puts.map((p) => p.part).sort()).toEqual([1, 2, 3]);
    expect(r.server.puts.filter((p) => p.part === 1)).toHaveLength(1); // part 1 was not sent again
  });
});

describe('cancel', () => {
  it('stops the requests, aborts the upload on the server, forgets it and rejects as cancelled', async () => {
    const r = rig(
      20,
      () => (_p, o) =>
        new Promise<void>((_, reject) => {
          o.signal.addEventListener('abort', () =>
            reject(new DOMException('aborted', 'AbortError')),
          );
        }),
    );
    const done = r.upload.run();
    await vi.waitFor(() => expect(r.maxInFlight()).toBeGreaterThan(0));
    r.upload.cancel();
    await expect(done).rejects.toMatchObject({ code: 'cancelled' });
    expect(r.server.calls).toContain('abort');
    expect(r.store.map.size).toBe(0);
    expect(r.upload.progress.phase).toBe('cancelled');
  });

  it('cancels while hashing', async () => {
    const r = rig(20, okPut);
    r.hash.mockImplementation(
      (_f: File, o?: { signal?: AbortSignal }) =>
        new Promise((_, reject) => {
          o?.signal?.addEventListener('abort', () =>
            reject(new DOMException('aborted', 'AbortError')),
          );
        }),
    );
    const done = r.upload.run();
    await vi.waitFor(() => expect(r.hash).toHaveBeenCalled());
    r.upload.cancel();
    await expect(done).rejects.toMatchObject({ code: 'cancelled' });
    expect(r.server.calls).not.toContain('start');
  });
});

describe('error mapping', () => {
  it('names the limit and the number for each cap', async () => {
    const cases: [ApiError, RegExp][] = [
      [apiError('upload.too_large', 413), /10 GB/],
      [
        apiError('upload.limit_exceeded', 422, { limit: 'max_fps' }),
        /faster than 60 frames per second/,
      ],
      [apiError('upload.limit_exceeded', 422, { limit: 'max_width' }), /wider than 4096 px/],
      [
        apiError('upload.limit_exceeded', 422, { limit: 'max_duration_seconds' }),
        /longer than 6 hours/,
      ],
    ];
    for (const [error, expected] of cases) {
      const r = rig(10, okPut);
      if (error.code === 'upload.too_large') r.server.failStart = error;
      else r.server.completeScript = [() => Promise.reject(error)];
      const caught = (await r.upload.run().catch((e) => e)) as ApiError;
      expect(caught.code).toBe(error.code);
      expect(caught.message).toMatch(expected);
      expect(caught.fix).not.toBe('server fix'); // our own next step, not the generic one
      expect(r.store.map.size).toBe(0); // a refused file is not resumable
    }
  });

  it('maps a changed file, and keeps the server text for codes it has no words for', async () => {
    const a = rig(10, okPut);
    a.server.completeScript = [() => Promise.reject(apiError('upload.checksum_mismatch', 422))];
    await expect(a.upload.run()).rejects.toMatchObject({
      code: 'upload.checksum_mismatch',
      message: expect.stringContaining('changed while it was being sent'),
    });
    const b = rig(10, okPut);
    b.server.failStart = apiError('upload.unsupported_type', 415);
    await expect(b.upload.run()).rejects.toMatchObject({
      code: 'upload.unsupported_type',
      message: 'server says upload.unsupported_type',
      fix: 'server fix',
    });
  });
});

describe('finishing', () => {
  it('waits out a lost answer from complete by polling the upload, then registers', async () => {
    const r = rig(10, okPut);
    r.server.completeScript = [
      () => {
        r.server.statusAfterComplete = 'complete';
        throw apiError('unknown', 524);
      },
    ];
    // the server finished while the answer was lost: status now says complete
    const original = r.server.api.status;
    r.server.api.status = async (id) => {
      r.server.status = 'complete';
      return original(id);
    };
    const asset = await r.upload.run();
    expect(asset).toMatchObject({ path: 'gig.mp4' });
    expect(r.sleeps).toContain(5000);
    expect(r.server.calls.filter((c) => c === 'complete')).toHaveLength(1);
  });

  it('asks again when the upload is still open after a lost answer', async () => {
    const r = rig(10, okPut);
    r.server.completeScript = [() => Promise.reject(apiError('network', 0))];
    await r.upload.run();
    expect(r.server.calls.filter((c) => c === 'complete')).toHaveLength(2);
  });
});
