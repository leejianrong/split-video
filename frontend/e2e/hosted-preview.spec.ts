import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import type { AddressInfo } from 'node:net';
import type { Page } from '@playwright/test';
import { test, expect, openEditor, type App } from './fixtures';

// Streaming preview in hosted mode (SPL-229). The editor is the real built app on a real local server; the hosted
// parts are faked as in hosted-upload.spec.ts: whoami and the session say "signed in on a hosted deployment", and
// `GET /assets/{id}/proxy/url` answers with a URL on a second server (its own origin, like an object store) that serves
// the real proxy file with Range support. The draft the editor plays while a chunk renders must come from that URL,
// with ranged reads and no cookie, and the API must not serve the video.

const frame = (page: Page) => page.getByTestId('preview-frame');

interface Hit {
  range: string | undefined;
  status: number;
  cookie: string | undefined;
  authorization: string | undefined;
}

/** A tiny object store: GET with `Range` (206 and Content-Range), HEAD, one file. */
function storeFor(file: string) {
  const hits: Hit[] = [];
  const server = http.createServer((req, res) => {
    const size = fs.statSync(file).size;
    const range = /^bytes=(\d*)-(\d*)$/.exec(req.headers.range ?? '');
    let start = 0;
    let end = size - 1;
    let status = 200;
    if (range) {
      status = 206;
      if (range[1] === '') start = Math.max(0, size - Number(range[2]));
      else {
        start = Number(range[1]);
        if (range[2] !== '') end = Math.min(end, Number(range[2]));
      }
    }
    const headers: http.OutgoingHttpHeaders = {
      'Content-Type': 'video/mp4',
      'Accept-Ranges': 'bytes',
      'Content-Length': end - start + 1,
    };
    if (status === 206) headers['Content-Range'] = `bytes ${start}-${end}/${size}`;
    hits.push({
      range: req.headers.range,
      status,
      cookie: req.headers.cookie,
      authorization: req.headers.authorization,
    });
    res.writeHead(status, headers);
    if (req.method === 'HEAD') return res.end();
    fs.createReadStream(file, { start, end }).pipe(res);
  });
  return {
    hits,
    async start(): Promise<string> {
      await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
      return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    },
    stop() {
      server.closeAllConnections();
      server.close();
    },
  };
}

async function proxyAsset(app: App): Promise<string> {
  const post = async (url: string, body?: unknown) => {
    const r = await fetch(`${app.baseURL}/api/v1${url}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(20_000),
    });
    if (!r.ok) throw new Error(`${url} ${r.status}`);
    return (await r.json()) as { id?: string; job_id?: string };
  };
  const asset = await post('/assets/register', { path: 'gig.mp4' });
  const { job_id } = await post(`/assets/${asset.id}/proxy`, { force: false });
  await expect
    .poll(
      async () => {
        const r = await fetch(`${app.baseURL}/api/v1/jobs/${job_id}`);
        return ((await r.json()) as { state: string }).state;
      },
      { timeout: 60_000 },
    )
    .toBe('done');
  return asset.id!;
}

test('hosted: the draft plays the proxy from object storage with ranged reads, not through the API', async ({
  page,
  app,
}) => {
  test.setTimeout(120_000);
  const assetId = await proxyAsset(app);
  const store = storeFor(path.join(app.dir, '.split-video-cache', 'gig.mp4.proxy.mp4'));
  const origin = await store.start();
  try {
    const mediaRequests: string[] = [];
    page.on('request', (r) => {
      if (r.url().includes('/api/v1/media/asset/')) mediaRequests.push(r.url());
    });
    await page.route('**/api/v1/whoami', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'u1', name: 'Ann', kind: 'user', auth_required: true }),
      }),
    );
    await page.route('**/api/v1/auth/session', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          account: { id: 'u1', name: 'Ann' },
          credential: 'session',
          scopes: ['read', 'write', 'render'],
          csrf_token: 't',
        }),
      }),
    );
    let asked = 0;
    await page.route('**/api/v1/assets/*/proxy/url', (route) => {
      asked += 1;
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          url: `${origin}/gig.mp4.proxy.mp4?X-Amz-Signature=fake`,
          direct: true,
          expires_in: 900,
          content_type: 'video/mp4',
        }),
      });
    });

    await openEditor(page, app);
    const codecs = await page.evaluate(() =>
      document.createElement('video').canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"'),
    );
    test.skip(codecs === '', 'this browser build cannot decode H.264 and AAC');
    // The library card must know the proxy exists before the editor looks for a URL.
    await expect(page.getByTestId('media-card').first()).toBeVisible();
    expect(assetId).toMatch(/^a_/);

    const ruler = (await page.getByTestId('ruler').boundingBox())!;
    await page.mouse.click(ruler.x + ruler.width * 0.5, ruler.y + ruler.height / 2);
    await expect(page.getByTestId('preview-still')).toBeVisible();
    // Keep the server's one preview worker busy so the chunk is not ready and the draft plays (as playback.spec.ts).
    for (const height of [240, 220, 200, 180, 160, 140]) {
      await fetch(`${app.baseURL}/api/v1/project/preview-range?path=gig.mp4`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ start: 30, end: 60, height }),
        signal: AbortSignal.timeout(10_000),
      });
    }
    await page.keyboard.press('Space');
    await expect(frame(page)).toHaveAttribute('data-showing', 'draft', { timeout: 20_000 });

    const draft = page.getByTestId('preview-draft');
    expect(await draft.evaluate((v: HTMLVideoElement) => v.currentSrc)).toContain(origin);
    expect(await draft.evaluate((v: HTMLVideoElement) => !v.paused)).toBe(true);
    expect(asked).toBeGreaterThan(0);

    // Playing and seeking went by ranged reads on the store; nothing of ours rode along; the API served no video.
    expect(store.hits.length).toBeGreaterThan(0);
    expect(store.hits.some((h) => h.status === 206 && h.range)).toBe(true);
    // A seek in the draft is answered from the store too (the proxy's index is up front, so no full download).
    const landed = await draft.evaluate(async (v: HTMLVideoElement) => {
      const seeked = new Promise<void>((resolve) =>
        v.addEventListener('seeked', () => resolve(), { once: true }),
      );
      v.currentTime = 12;
      await seeked;
      return v.currentTime;
    });
    expect(Math.abs(landed - 12)).toBeLessThan(1);
    expect(store.hits.every((h) => h.cookie === undefined && h.authorization === undefined)).toBe(
      true,
    );
    expect(mediaRequests).toEqual([]);
    await page.keyboard.press('Space');
  } finally {
    store.stop();
  }
});
