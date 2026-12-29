import { describe, expect, it } from 'vitest';
import { PutFailure } from './resumableUpload';
import { xhrTransport, type PutXhr } from './xhrTransport';

class FakeXhr implements PutXhr {
  upload: PutXhr['upload'] = { onprogress: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  timeout = 0;
  withCredentials = true;
  status = 0;
  method = '';
  url = '';
  headers: Record<string, string> = {};
  body: Blob | null = null;
  open(method: string, url: string) {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value;
  }
  send(body: Blob) {
    this.body = body;
  }
  abort() {
    this.onabort?.();
  }
}

const part = (headers: Record<string, string> = {}) => ({
  url: 'https://storage.example/obj?X-Amz-Signature=abc',
  headers,
  body: new Blob(['hello']),
});

describe('xhrTransport', () => {
  it('PUTs the body to the URL without credentials and only with the signed headers', async () => {
    const xhr = new FakeXhr();
    const progress: number[] = [];
    const done = xhrTransport(() => xhr).put(
      part({ 'Content-Length': '5', 'Content-Type': 'video/mp4' }),
      {
        onProgress: (n) => progress.push(n),
        signal: new AbortController().signal,
      },
    );
    xhr.upload.onprogress?.({ loaded: 3 });
    xhr.status = 200;
    xhr.onload?.();
    await done;
    expect(xhr.method).toBe('PUT');
    expect(xhr.withCredentials).toBe(false);
    // Content-Length is the browser's to set; the cookie, CSRF token and API key are never added here.
    expect(xhr.headers).toEqual({ 'Content-Type': 'video/mp4' });
    expect(progress).toEqual([3]);
    expect(xhr.body).toBeInstanceOf(Blob);
  });

  it('rejects with the status of a refusal, 0 for a network failure, and AbortError on abort', async () => {
    const refused = new FakeXhr();
    const a = xhrTransport(() => refused).put(part(), {
      onProgress() {},
      signal: new AbortController().signal,
    });
    refused.status = 403;
    refused.onload?.();
    await expect(a).rejects.toEqual(expect.objectContaining({ status: 403 }));
    await expect(a).rejects.toBeInstanceOf(PutFailure);

    const down = new FakeXhr();
    const b = xhrTransport(() => down).put(part(), {
      onProgress() {},
      signal: new AbortController().signal,
    });
    down.onerror?.();
    await expect(b).rejects.toMatchObject({ status: 0 });

    const stopped = new FakeXhr();
    const controller = new AbortController();
    const c = xhrTransport(() => stopped).put(part(), {
      onProgress() {},
      signal: controller.signal,
    });
    controller.abort();
    await expect(c).rejects.toMatchObject({ name: 'AbortError' });
  });
});
