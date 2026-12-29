import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import type { Page, Route } from '@playwright/test';
import { test, expect, openApp } from './fixtures';

// Hosted-mode upload in the real browser (SPL-228). The editor is the real built app served by a local
// `split-video edit`; what the hosted server would do is faked at two seams:
//   - `/api/v1/auth/*` and `/api/v1/uploads*` are answered by `page.route` handlers that follow the real API's shapes
//     (docs/api.md), so the app believes it is signed in on a hosted deployment;
//   - the object store is a small HTTP server on its own port (its own origin, like S3): it answers CORS preflights,
//     records every part it receives and the headers it came with.
// The Python side of the same flow (real S3 semantics, ranged reads, cross-user 404) is tests/integration.

const PART = 256 * 1024;
const FILE = 3 * PART - 100; // three parts, the last one short
const CSRF = 'csrf-test-token';

interface Stored {
  part: number;
  bytes: number;
  headers: http.IncomingHttpHeaders;
}

class FakeStorage {
  server: http.Server;
  received: Stored[] = [];
  /** Parts that wait here until `release()`: the test decides when a part may finish. */
  held = new Set<number>();
  #waiters: (() => void)[] = [];
  #origin = '';

  constructor() {
    this.server = http.createServer((req, res) => {
      const cors = {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'PUT, OPTIONS',
        'Access-Control-Allow-Headers': '*',
        'Access-Control-Expose-Headers': 'ETag',
      };
      if (req.method === 'OPTIONS') {
        res.writeHead(204, cors).end();
        return;
      }
      const part = Number(new URL(req.url ?? '', 'http://x').searchParams.get('part'));
      let bytes = 0;
      req.on('data', (chunk: Buffer) => (bytes += chunk.length));
      req.on('error', () => undefined);
      req.on('end', async () => {
        if (this.held.has(part)) await new Promise<void>((r) => this.#waiters.push(r));
        if (req.socket.destroyed) return; // the browser gave up on this request: nothing was stored
        this.received.push({ part, bytes, headers: req.headers });
        res.writeHead(200, { ...cors, ETag: `"etag-${part}"` }).end();
      });
    });
  }

  async start(): Promise<string> {
    await new Promise<void>((r) => this.server.listen(0, '127.0.0.1', r));
    this.#origin = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
    return this.#origin;
  }

  release(): void {
    this.held.clear();
    for (const w of this.#waiters.splice(0)) w();
  }

  stop(): void {
    this.release();
    this.server.closeAllConnections();
    this.server.close();
  }
}

/** The hosted API's auth and upload routes, with the state a real server would keep (which parts are stored). */
function fakeHostedApi(
  page: Page,
  storage: FakeStorage,
  origin: string,
  expectedSha: () => string,
) {
  const log: { method: string; path: string; csrf: string | undefined; bodyBytes: number }[] = [];
  let started = 0;
  const state = (status = 'uploading') => ({
    upload_id: 'up-1',
    status,
    name: 'gig.mp4',
    media_id: 'gig.mp4',
    size: FILE,
    sha256: expectedSha(),
    part_size: PART,
    part_count: 3,
    parts_uploaded: [...new Map(storage.received.map((r) => [r.part, r.bytes]))].map(
      ([part_number, size]) => ({ part_number, size }),
    ),
    deduplicated: false,
    limits: {
      max_bytes: 10 * 1024 ** 3,
      max_duration_seconds: 21600,
      max_width: 4096,
      max_fps: 60,
    },
  });
  const json = (route: Route, body: unknown, status = 200) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

  return {
    log,
    starts: () => started,
    async install(): Promise<void> {
      await page.route('**/api/v1/**', async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        const path = url.pathname.replace('/api/v1', '');
        log.push({
          method: request.method(),
          path,
          csrf: request.headers()['x-csrf-token'],
          bodyBytes: request.postDataBuffer()?.length ?? 0,
        });
        if (path === '/whoami') {
          return json(route, { id: 'u1', name: 'Ann', kind: 'user', auth_required: true });
        }
        if (path === '/auth/session') {
          return json(route, {
            account: { id: 'u1', name: 'Ann', email: 'ann@example.test' },
            credential: 'session',
            scopes: ['read', 'write', 'render'],
            csrf_token: CSRF,
          });
        }
        if (path === '/uploads' && request.method() === 'POST') {
          started += 1;
          const body = request.postDataJSON() as { sha256: string; size: number };
          expect(body.sha256).toBe(expectedSha()); // the worker hashed the file the way Node does
          expect(body.size).toBe(FILE);
          return json(route, state(), 201);
        }
        if (path === '/uploads/up-1' && request.method() === 'GET') return json(route, state());
        if (path === '/uploads/up-1/parts') {
          const { part_numbers } = request.postDataJSON() as { part_numbers: number[] };
          return json(route, {
            upload_id: 'up-1',
            parts: part_numbers.map((n) => ({
              part_number: n,
              size: n < 3 ? PART : FILE - 2 * PART,
              method: 'PUT',
              url: `${origin}/gig.mp4?part=${n}&X-Amz-Signature=fake`,
              headers: { 'Content-Length': String(n < 3 ? PART : FILE - 2 * PART) },
              expires_in: 3600,
            })),
          });
        }
        if (path === '/uploads/up-1/complete') {
          return json(route, state('complete'));
        }
        return route.continue(); // register, browse, assets ...: the real local server
      });
    },
  };
}

function gigBytes(): Buffer {
  const data = Buffer.alloc(FILE);
  for (let i = 0; i < FILE; i++) data[i] = (i * 7 + 3) & 0xff;
  return data;
}
/** The file on disk: choosing it twice gives the browser the same name, size and modified time, as a person would. */
function onDisk(data: Buffer): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sv-upload-'));
  const file = path.join(dir, 'gig.mp4');
  fs.writeFileSync(file, data);
  return file;
}
const sha = (b: Buffer) => createHash('sha256').update(b).digest('hex');

test.use({ seedMedia: true });

test('local mode shows no sign-in screen', async ({ page, app }) => {
  await openApp(page, app);
  await expect(page.getByTestId('drop-zone').or(page.getByTestId('library-list'))).toBeVisible();
  await expect(page.getByTestId('sign-in')).toHaveCount(0);
  await expect(page.getByTestId('sign-out')).toHaveCount(0);
});

test('hosted: signed out shows the sign-in screen, which starts the login', async ({
  page,
  app,
}) => {
  await page.route('**/api/v1/whoami', (route) =>
    route.fulfill({
      status: 401,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'unauthorized', error: 'unauthorized' }),
    }),
  );
  await openApp(page, app);
  await expect(page.getByTestId('sign-in')).toBeVisible();
  const href = await page.getByTestId('sign-in-link').getAttribute('href');
  expect(href).toMatch(/^\/api\/v1\/auth\/login\?return_to=%2Fapp%2F/);
});

test('hosted: a file goes to storage in parts, with the CSRF token on API calls and nothing of ours on storage', async ({
  page,
  app,
}) => {
  const data = gigBytes();
  const chosen = onDisk(data);
  const storage = new FakeStorage();
  const origin = await storage.start();
  try {
    const api = fakeHostedApi(page, storage, origin, () => sha(data));
    await api.install();
    await openApp(page, app);
    await expect(page.getByTestId('drop-zone')).toBeVisible();
    await page.setInputFiles('[data-testid=file-input]', chosen);
    // The server-side register (the real local server) reads gig.mp4 from the workspace.
    await expect(page.getByTestId('chosen-name')).toHaveText('gig.mp4', { timeout: 30_000 });

    expect(storage.received.map((r) => r.part).sort()).toEqual([1, 2, 3]);
    expect(storage.received.map((r) => r.bytes).sort((a, b) => a - b)).toEqual(
      [FILE - 2 * PART, PART, PART].sort((a, b) => a - b),
    );
    // Direct-to-storage requests carry no cookie, no CSRF token and no API credential.
    for (const r of storage.received) {
      expect(r.headers.cookie).toBeUndefined();
      expect(r.headers['x-csrf-token']).toBeUndefined();
      expect(r.headers.authorization).toBeUndefined();
    }
    // Every API change carries the session's CSRF token, and no API request carries file bytes.
    const changes = api.log.filter((e) => e.method !== 'GET' && e.method !== 'HEAD');
    expect(changes.length).toBeGreaterThan(0);
    expect(changes.every((e) => e.csrf === CSRF)).toBe(true);
    expect(api.log.every((e) => e.bodyBytes < 4096)).toBe(true);
  } finally {
    storage.stop();
  }
});

test('hosted: pause, reload, choose the file again, and only the missing part is sent', async ({
  page,
  app,
}) => {
  const data = gigBytes();
  const chosen = onDisk(data);
  const storage = new FakeStorage();
  const origin = await storage.start();
  try {
    const api = fakeHostedApi(page, storage, origin, () => sha(data));
    await api.install();
    storage.held.add(3); // parts 1 and 2 land; part 3 never finishes until we say so
    await openApp(page, app);
    await page.setInputFiles('[data-testid=file-input]', chosen);
    await expect.poll(() => storage.received.map((r) => r.part).sort()).toEqual([1, 2]);
    await expect(page.getByTestId('upload-stage')).toHaveAttribute('data-phase', 'uploading');
    await page.getByTestId('upload-pause').click();
    await expect(page.getByTestId('upload-stage')).toHaveAttribute('data-phase', 'paused');
    await expect(page.getByTestId('upload-resume')).toBeVisible();

    // The tab goes away mid-upload. The upload is remembered by name, size and modified time.
    storage.release();
    await page.reload();
    await openApp(page, app, '#/p/gig.mp4');
    await page.getByTestId('media-grid').or(page.getByTestId('panel-empty')).first().waitFor();
    await expect(page.getByTestId('pending-uploads')).toContainText('gig.mp4');

    await page.setInputFiles('[data-testid=import-input]', chosen);
    await expect.poll(() => storage.received.map((r) => r.part).sort()).toEqual([1, 2, 3]);
    await expect(page.getByTestId('upload-card')).toHaveCount(0, { timeout: 30_000 });
    // Parts 1 and 2 were stored once; the second attempt asked the server what it held and skipped them.
    expect(storage.received.filter((r) => r.part === 1)).toHaveLength(1);
    expect(storage.received.filter((r) => r.part === 2)).toHaveLength(1);
    expect(api.starts()).toBe(1);
  } finally {
    storage.stop();
  }
});

test('hosted: a file over the limit is explained with the number', async ({ page, app }) => {
  await page.route('**/api/v1/whoami', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ id: 'u1', kind: 'user', auth_required: true }),
    }),
  );
  await page.route('**/api/v1/auth/session', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        account: { id: 'u1' },
        credential: 'session',
        scopes: ['read', 'write'],
        csrf_token: CSRF,
      }),
    }),
  );
  await page.route('**/api/v1/uploads', (route) =>
    route.fulfill({
      status: 413,
      contentType: 'application/json',
      body: JSON.stringify({
        detail: 'too large',
        code: 'upload.too_large',
        message: 'too large',
        fix: 'smaller',
        details: { max_bytes: 10 * 1024 ** 3 },
      }),
    }),
  );
  await openApp(page, app);
  await page.setInputFiles('[data-testid=file-input]', {
    name: 'huge.mp4',
    mimeType: 'video/mp4',
    buffer: Buffer.alloc(1024),
  });
  const error = page.getByTestId('upload-error');
  await expect(error).toContainText('10 GB');
});
