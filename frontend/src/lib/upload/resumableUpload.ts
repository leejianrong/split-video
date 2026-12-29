import { ApiError, type AssetOut } from '../api/client';
import type { FileHasher } from './hashFile';
import {
  DEFAULT_LIMITS,
  cancelledError,
  mapUploadError,
  networkError,
  partError,
  type Limits,
} from './uploadErrors';

/**
 * One file going to the object store in parts (docs/hosted/storage-backends.md#resumable-upload): hash it, start the
 * upload (or learn it is already stored), PUT the missing parts straight to their presigned URLs a few at a time, join
 * them, register the asset. No file bytes ever go to the API. The network is behind `UploadApi` and `PartTransport`, so
 * the tests drive this with a fake server and a fake clock.
 */

export interface UploadState {
  upload_id: string;
  status: string;
  name: string;
  media_id: string;
  size: number;
  sha256: string;
  part_size: number;
  part_count: number;
  parts_uploaded: { part_number: number; size: number }[];
  deduplicated: boolean;
  limits: Limits;
}

export interface PartUrl {
  part_number: number;
  size: number;
  url: string;
  headers: Record<string, string>;
}

export interface UploadApi {
  start(body: { name: string; size: number; sha256: string; folder: string }): Promise<UploadState>;
  status(uploadId: string): Promise<UploadState>;
  partUrls(uploadId: string, numbers: number[]): Promise<PartUrl[]>;
  complete(uploadId: string): Promise<UploadState>;
  abort(uploadId: string): Promise<void>;
  register(mediaId: string): Promise<AssetOut>;
}

/** What a failed PUT looks like to the retry logic: `status` 0 is a network failure. */
export class PutFailure extends Error {
  readonly status: number;
  constructor(status: number) {
    super(`storage answered ${status}`);
    this.status = status;
  }
}

export interface PartTransport {
  /** PUT `body` to `part.url`; reject with `PutFailure`. An abort rejects with a `DOMException` named `AbortError`. */
  put(
    part: { url: string; headers: Record<string, string>; body: Blob },
    options: { onProgress: (loaded: number) => void; signal: AbortSignal },
  ): Promise<void>;
}

/** Remembers which server-side upload belongs to which file, so choosing the file again after a reload resumes it. */
export interface ResumeStore {
  get(key: string): string | null;
  set(key: string, entry: { uploadId: string; name: string; size: number }): void;
  delete(key: string): void;
}

export type Phase =
  'hashing' | 'starting' | 'uploading' | 'paused' | 'finishing' | 'done' | 'failed' | 'cancelled';

export interface UploadProgress {
  phase: Phase;
  /** Bytes of the file hashed so far (phase `hashing`). */
  hashed: number;
  /** Bytes stored or sent so far. */
  loaded: number;
  total: number;
  partsDone: number;
  partCount: number;
  /** Bytes per second over the last few seconds; 0 until there is a sample. */
  speed: number;
  /** Seconds left at the current speed, or null when unknown. */
  eta: number | null;
  /** True when the server already held this exact file: nothing was sent. */
  deduplicated: boolean;
  /** True when parts from an earlier attempt were found and skipped. */
  resumed: boolean;
}

export interface UploadDeps {
  api: UploadApi;
  transport: PartTransport;
  hash: FileHasher;
  store?: ResumeStore;
  now?: () => number;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  random?: () => number;
}

export interface UploadOptions {
  folder?: string;
  /** Parts in flight at once. */
  concurrency?: number;
  /** Tries per part before the upload fails (the parts already stored are kept). */
  maxAttempts?: number;
  onChange?: (progress: UploadProgress) => void;
}

export const fingerprint = (file: { name: string; size: number; lastModified?: number }): string =>
  `${file.name}|${file.size}|${file.lastModified ?? 0}`;

const SPEED_WINDOW_MS = 8_000;
const BASE_DELAY_MS = 1_000;
const MAX_DELAY_MS = 30_000;
// The server joins the parts, reads the whole file once to hash and probe it, and only then answers `complete`: for
// a 10 GB file that outlasts a tunnel's read timeout (125 s), so a dropped answer is waited out by polling the state.
const FINISH_POLL_MS = 5_000;
const FINISH_DEADLINE_MS = 15 * 60_000;

const isAbort = (cause: unknown) => cause instanceof DOMException && cause.name === 'AbortError';
const retryableStatus = (status: number) =>
  status === 0 || status === 408 || status === 429 || status >= 500;
// A presigned URL that expired (or was signed for another time skew) answers 403: ask for a fresh one and go on.
const refreshableStatus = (status: number) => status === 401 || status === 403;
const TERMINAL = new Set([
  'upload.not_found',
  'upload.not_active',
  'upload.checksum_mismatch',
  'upload.limit_exceeded',
  'upload.too_large',
  'upload.empty',
  'upload.invalid_name',
  'upload.unsupported_type',
  'media.unreadable',
]);

const defaultSleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    if (signal.aborted) return reject(new DOMException('aborted', 'AbortError'));
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException('aborted', 'AbortError'));
    };
    signal.addEventListener('abort', onAbort, { once: true });
  });

export class ResumableUpload {
  readonly #file: File;
  readonly #deps: UploadDeps;
  readonly #options: Required<Pick<UploadOptions, 'concurrency' | 'maxAttempts'>> & UploadOptions;
  readonly #now: () => number;
  readonly #sleep: (ms: number, signal: AbortSignal) => Promise<void>;
  readonly #random: () => number;

  #progress: UploadProgress;
  #limits: Limits = DEFAULT_LIMITS;
  #uploadId: string | null = null;
  #cancelled = new AbortController(); // for good
  #round = new AbortController(); // for this stretch of sending: a pause ends it
  #paused = false;
  #resync = false; // after a pause, ask the server which parts it holds before sending more
  #resumeGate: (() => void) | null = null;
  #stored = new Map<number, number>(); // part number -> bytes the server holds
  #inflight = new Map<number, number>(); // part number -> bytes sent so far
  #samples: { at: number; loaded: number }[] = [];
  #started = false;

  constructor(file: File, deps: UploadDeps, options: UploadOptions = {}) {
    this.#file = file;
    this.#deps = deps;
    this.#options = {
      ...options,
      concurrency: options.concurrency ?? 3,
      maxAttempts: options.maxAttempts ?? 5,
    };
    this.#now = deps.now ?? Date.now;
    this.#sleep = deps.sleep ?? defaultSleep;
    this.#random = deps.random ?? Math.random;
    this.#progress = {
      phase: 'hashing',
      hashed: 0,
      loaded: 0,
      total: file.size,
      partsDone: 0,
      partCount: 0,
      speed: 0,
      eta: null,
      deduplicated: false,
      resumed: false,
    };
  }

  get progress(): UploadProgress {
    return this.#progress;
  }

  /** Stop sending (what is in flight is dropped; whole parts already stored stay). `resume` carries on. */
  pause(): void {
    if (this.#paused || this.#progress.phase !== 'uploading') return;
    this.#paused = true;
    this.#resync = true;
    this.#update({ phase: 'paused', speed: 0, eta: null });
    this.#round.abort();
  }

  resume(): void {
    if (!this.#paused) return;
    this.#paused = false;
    this.#round = new AbortController();
    this.#update({ phase: 'uploading' });
    this.#resumeGate?.();
    this.#resumeGate = null;
  }

  /** Give up: stops the requests, drops the upload on the server and forgets it here. `run` rejects with `cancelled`. */
  cancel(): void {
    if (this.#cancelled.signal.aborted) return;
    this.#cancelled.abort();
    this.#round.abort();
    this.#resumeGate?.();
    const id = this.#uploadId;
    if (id) void this.#deps.api.abort(id).catch(() => undefined);
    this.#forget();
  }

  async run(): Promise<AssetOut> {
    if (this.#started) throw new Error('an upload runs once');
    this.#started = true;
    try {
      const asset = await this.#run();
      this.#update({ phase: 'done', speed: 0, eta: 0 });
      return asset;
    } catch (cause) {
      if (this.#cancelled.signal.aborted || isAbort(cause)) {
        this.#update({ phase: 'cancelled', speed: 0, eta: null });
        throw cancelledError();
      }
      const error =
        cause instanceof ApiError
          ? mapUploadError(cause, this.#limits)
          : cause instanceof PutFailure
            ? partError(0, cause.status, 0, false)
            : cause;
      if (error instanceof ApiError && TERMINAL.has(error.code)) this.#forget();
      this.#update({ phase: 'failed', speed: 0, eta: null });
      throw error;
    }
  }

  // --- the steps -----------------------------------------------------------------------------------------

  async #run(): Promise<AssetOut> {
    const { api } = this.#deps;
    let state = await this.#resumeEarlier();
    if (!state) {
      const sha256 = await this.#hash();
      this.#update({ phase: 'starting' });
      state = await this.#guard(() =>
        api.start({
          name: this.#file.name,
          size: this.#file.size,
          sha256,
          folder: this.#options.folder ?? '',
        }),
      );
    }
    this.#adopt(state);
    if (state.status === 'complete') return this.#register(state, state.deduplicated);
    this.#remember(state);
    await this.#sendParts(state);
    const done = await this.#finish(state);
    return this.#register(done, false);
  }

  /** A server-side upload remembered for this file (same name, size and modified time), when it is still open. */
  async #resumeEarlier(): Promise<UploadState | null> {
    const store = this.#deps.store;
    const key = fingerprint(this.#file);
    const id = store?.get(key);
    if (!store || !id) return null;
    try {
      const state = await this.#guard(() => this.#deps.api.status(id));
      if (state.status === 'uploading' && state.size === this.#file.size) {
        this.#update({ resumed: state.parts_uploaded.length > 0 });
        return state;
      }
    } catch (cause) {
      if (this.#cancelled.signal.aborted) throw cause;
      if (!(cause instanceof ApiError && TERMINAL.has(cause.code))) throw cause;
    }
    store.delete(key);
    return null;
  }

  async #hash(): Promise<string> {
    this.#update({ phase: 'hashing', hashed: 0 });
    return this.#deps.hash(this.#file, {
      signal: this.#cancelled.signal,
      onProgress: (done) => this.#update({ hashed: done }),
    });
  }

  #adopt(state: UploadState): void {
    this.#uploadId = state.upload_id;
    this.#limits = state.limits;
    this.#stored = new Map(state.parts_uploaded.map((p) => [p.part_number, p.size]));
    this.#refreshLoaded();
    this.#update({
      partCount: state.part_count,
      deduplicated: state.deduplicated,
      phase: state.status === 'complete' ? 'finishing' : 'uploading',
    });
  }

  #remember(state: UploadState): void {
    this.#deps.store?.set(fingerprint(this.#file), {
      uploadId: state.upload_id,
      name: state.name,
      size: state.size,
    });
  }

  #forget(): void {
    this.#deps.store?.delete(fingerprint(this.#file));
  }

  async #register(state: UploadState, deduplicated: boolean): Promise<AssetOut> {
    this.#update({ phase: 'finishing', deduplicated: deduplicated || this.#progress.deduplicated });
    const asset = await this.#guard(() => this.#deps.api.register(state.media_id));
    this.#forget();
    return asset;
  }

  /** Run an API call; stop early when cancelled. */
  async #guard<T>(call: () => Promise<T>): Promise<T> {
    if (this.#cancelled.signal.aborted) throw cancelledError();
    const result = await call();
    if (this.#cancelled.signal.aborted) throw cancelledError();
    return result;
  }

  // --- sending -------------------------------------------------------------------------------------------

  #partSize(state: UploadState, number: number): number {
    return number < state.part_count
      ? state.part_size
      : state.size - state.part_size * (state.part_count - 1);
  }

  async #sendParts(state: UploadState): Promise<void> {
    for (;;) {
      if (this.#cancelled.signal.aborted) throw cancelledError();
      if (this.#paused) {
        await new Promise<void>((resolve) => (this.#resumeGate = resolve));
        if (this.#cancelled.signal.aborted) throw cancelledError();
        continue;
      }
      if (this.#resync) {
        this.#resync = false;
        await this.#syncStored(state); // the server's list is the truth after a pause
      }
      const missing: number[] = [];
      for (let n = 1; n <= state.part_count; n++) {
        if (this.#stored.get(n) !== this.#partSize(state, n)) missing.push(n);
      }
      if (missing.length === 0) return;
      const round = this.#round.signal;
      const queue = [...missing];
      let failure: unknown = null;
      const worker = async () => {
        while (!round.aborted && failure === null) {
          const number = queue.shift();
          if (number === undefined) return;
          try {
            await this.#sendPart(state, number, round);
          } catch (cause) {
            if (round.aborted && isAbort(cause)) return;
            failure ??= cause;
            this.#round.abort(); // stop the others; a failure ends the round
            return;
          }
        }
      };
      await Promise.all(
        Array.from({ length: Math.min(this.#options.concurrency, queue.length) }, worker),
      );
      if (failure !== null && !(this.#paused && isAbort(failure))) {
        this.#inflight.clear();
        throw failure;
      }
      this.#inflight.clear();
      this.#refreshLoaded();
    }
  }

  async #syncStored(state: UploadState): Promise<void> {
    const fresh = await this.#guard(() => this.#deps.api.status(state.upload_id));
    this.#stored = new Map(fresh.parts_uploaded.map((p) => [p.part_number, p.size]));
    this.#refreshLoaded();
  }

  async #sendPart(state: UploadState, number: number, signal: AbortSignal): Promise<void> {
    const size = this.#partSize(state, number);
    const start = (number - 1) * state.part_size;
    const body = this.#file.slice(start, start + size);
    let target: PartUrl | null = null;
    for (let attempt = 1; ; attempt++) {
      try {
        target ??= await this.#partUrl(state, number);
        await this.#deps.transport.put(
          { url: target.url, headers: target.headers, body },
          {
            signal,
            onProgress: (loaded) => {
              this.#inflight.set(number, Math.min(loaded, size));
              this.#refreshLoaded();
            },
          },
        );
        this.#inflight.delete(number);
        this.#stored.set(number, size);
        this.#refreshLoaded();
        return;
      } catch (cause) {
        this.#inflight.delete(number);
        if (isAbort(cause) || signal.aborted) throw cause;
        if (cause instanceof ApiError && cause.status === 0 && cause.code === 'network') {
          // The API itself was unreachable (asking for the URL): the same retry rules as for storage.
        } else if (cause instanceof ApiError) {
          throw cause; // the server said no (not_active, invalid_part, ...): not a matter of trying again
        } else if (!(cause instanceof PutFailure)) {
          throw cause;
        }
        const status = cause instanceof PutFailure ? cause.status : 0;
        if (refreshableStatus(status))
          target = null; // a fresh URL for the next try
        else if (!retryableStatus(status)) throw partError(number, status, attempt, false);
        if (attempt >= this.#options.maxAttempts) throw partError(number, status, attempt, true);
        const delay = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** (attempt - 1));
        await this.#sleep(delay * (0.5 + this.#random() / 2), signal);
      }
    }
  }

  async #partUrl(state: UploadState, number: number): Promise<PartUrl> {
    let urls: PartUrl[];
    try {
      urls = await this.#deps.api.partUrls(state.upload_id, [number]);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 0) throw networkError();
      throw cause;
    }
    const url = urls.find((u) => u.part_number === number);
    if (!url) throw new Error(`the server gave no URL for part ${number}`);
    return url;
  }

  // --- finishing -----------------------------------------------------------------------------------------

  async #finish(state: UploadState): Promise<UploadState> {
    this.#update({ phase: 'finishing', speed: 0, eta: null });
    const { api } = this.#deps;
    const signal = this.#cancelled.signal;
    const deadline = this.#now() + FINISH_DEADLINE_MS;
    let tries = 0;
    for (;;) {
      try {
        return await this.#guard(() => api.complete(state.upload_id));
      } catch (cause) {
        const timedOut = cause instanceof ApiError && (cause.status === 0 || cause.status >= 502);
        if (!timedOut || ++tries > 3) throw cause;
      }
      // The answer was lost (a proxy's timeout). The server carries on, so wait for the upload to settle.
      for (;;) {
        await this.#sleep(FINISH_POLL_MS, signal);
        if (this.#now() > deadline) throw networkError();
        try {
          const now = await this.#guard(() => api.status(state.upload_id));
          if (now.status === 'complete') return now;
          if (now.status !== 'uploading') {
            throw new ApiError({
              code: 'upload.not_active',
              message: 'The server dropped the file after joining it.',
              fix: 'Add the file again.',
              status: 409,
            });
          }
          break; // still open: ask it to complete again
        } catch (cause) {
          if (cause instanceof ApiError && cause.code !== 'network') throw cause;
        }
      }
    }
  }

  // --- progress ------------------------------------------------------------------------------------------

  #refreshLoaded(): void {
    let loaded = 0;
    for (const size of this.#stored.values()) loaded += size;
    for (const [n, sent] of this.#inflight) if (!this.#stored.has(n)) loaded += sent;
    const at = this.#now();
    this.#samples.push({ at, loaded });
    while (this.#samples.length > 2 && at - this.#samples[0]!.at > SPEED_WINDOW_MS)
      this.#samples.shift();
    const first = this.#samples[0]!;
    const elapsed = (at - first.at) / 1000;
    const speed =
      this.#paused || elapsed < 0.5
        ? this.#progress.speed
        : Math.max(0, (loaded - first.loaded) / elapsed);
    const remaining = this.#progress.total - loaded;
    this.#update({
      loaded,
      partsDone: this.#stored.size,
      speed: this.#paused ? 0 : speed,
      eta: this.#paused || speed <= 0 ? null : Math.ceil(remaining / speed),
    });
  }

  #update(change: Partial<UploadProgress>): void {
    this.#progress = { ...this.#progress, ...change };
    this.#options.onChange?.(this.#progress);
  }
}
