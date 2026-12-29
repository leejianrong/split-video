import { PutFailure, type PartTransport } from './resumableUpload';

/** The part of XMLHttpRequest a part upload uses, so tests can inject a fake. */
export interface PutXhr {
  upload: { onprogress: ((event: { loaded: number }) => void) | null };
  onload: (() => void) | null;
  onerror: (() => void) | null;
  onabort: (() => void) | null;
  ontimeout: (() => void) | null;
  timeout: number;
  withCredentials: boolean;
  status: number;
  open(method: string, url: string): void;
  setRequestHeader(name: string, value: string): void;
  send(body: Blob): void;
  abort(): void;
}

// The browser sets these itself and refuses (with a console error) when a script tries.
const FORBIDDEN = new Set(['content-length', 'host', 'connection', 'transfer-encoding']);
// A 64 MiB part on a slow uplink: no byte for two minutes means the connection is dead.
const STALL_TIMEOUT_MS = 10 * 60_000;

/**
 * PUT a part straight to the object store with XMLHttpRequest (`fetch` cannot report upload progress). The request is
 * made without credentials and with only the headers the server signed, so no session cookie, CSRF token or API key
 * ever reaches the storage host. (A storage host on the same origin as the app would still get the cookie: the
 * browser sends it on same-origin XHR; production keeps storage on its own origin, see docs/hosted/upload-path.md.)
 */
export function xhrTransport(
  make: () => PutXhr = () => new XMLHttpRequest() as unknown as PutXhr,
): PartTransport {
  return {
    put(part, { onProgress, signal }) {
      return new Promise<void>((resolve, reject) => {
        if (signal.aborted) return reject(new DOMException('aborted', 'AbortError'));
        const xhr = make();
        const abort = () => xhr.abort();
        const done = () => signal.removeEventListener('abort', abort);
        xhr.open('PUT', part.url);
        xhr.withCredentials = false;
        xhr.timeout = STALL_TIMEOUT_MS;
        for (const [name, value] of Object.entries(part.headers)) {
          if (!FORBIDDEN.has(name.toLowerCase())) xhr.setRequestHeader(name, value);
        }
        xhr.upload.onprogress = (event) => onProgress(event.loaded);
        xhr.onload = () => {
          done();
          if (xhr.status >= 200 && xhr.status < 300) resolve();
          else reject(new PutFailure(xhr.status));
        };
        xhr.onerror = xhr.ontimeout = () => {
          done();
          reject(new PutFailure(0));
        };
        xhr.onabort = () => {
          done();
          reject(new DOMException('aborted', 'AbortError'));
        };
        signal.addEventListener('abort', abort, { once: true });
        xhr.send(part.body);
      });
    },
  };
}
