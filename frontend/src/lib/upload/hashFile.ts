import { hashSliceable } from './sha256';

export interface HashOptions {
  onProgress?: (done: number) => void;
  signal?: AbortSignal;
}

export type FileHasher = (file: File, options?: HashOptions) => Promise<string>;

/**
 * The SHA-256 of a file, never holding more than a chunk of it in memory. In a browser it runs in a worker so the page
 * does not freeze; where there is no worker (tests, old browsers) it hashes on the calling thread, a chunk at a time.
 */
export const hashFile: FileHasher = (file, options = {}) => {
  if (typeof Worker === 'undefined') return hashSliceable(file, options);
  return new Promise<string>((resolve, reject) => {
    const worker = new Worker(new URL('./hash.worker.ts', import.meta.url), { type: 'module' });
    const stop = () => worker.terminate();
    const abort = () => {
      stop();
      reject(new DOMException('hashing was cancelled', 'AbortError'));
    };
    if (options.signal?.aborted) return abort();
    options.signal?.addEventListener('abort', abort, { once: true });
    worker.onmessage = (
      event: MessageEvent<{ progress?: number; sha256?: string; error?: string }>,
    ) => {
      const { progress, sha256, error } = event.data;
      if (progress !== undefined) options.onProgress?.(progress);
      else {
        options.signal?.removeEventListener('abort', abort);
        stop();
        if (sha256) resolve(sha256);
        else reject(new Error(error ?? 'hashing failed'));
      }
    };
    worker.onerror = () => {
      options.signal?.removeEventListener('abort', abort);
      stop();
      reject(new Error('hashing failed'));
    };
    worker.postMessage({ file });
  });
};
