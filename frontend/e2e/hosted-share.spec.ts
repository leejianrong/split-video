import type { Page, Route } from '@playwright/test';
import { test, expect, openApp } from './fixtures';

// Share links in the real browser (SPL-223): the owner's dialog and the link holder's screen. Like hosted-trash.spec.ts,
// the app runs from a local `split-video edit` and the hosted API is answered by `page.route` handlers that follow the
// real shapes (the Python side is tests/integration/test_share_links.py).

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const LINK = {
  id: 's_1',
  project: 'reel',
  role: 'view',
  prefix: 'svs_abcd',
  status: 'active',
  created_at: 1,
  expires_at: Date.now() / 1000 + 7 * 86400,
  revoked_at: null,
};

async function signedIn(page: Page) {
  await page.route('**/api/v1/whoami', (route) =>
    json(route, { id: 'u1', kind: 'user', auth_required: true }),
  );
  await page.route('**/api/v1/auth/session', (route) =>
    json(route, {
      account: { id: 'acct-1', name: 'Ann', email: 'ann@example.test' },
      credential: 'session',
      scopes: ['read', 'write', 'render'],
      csrf_token: 'csrf',
    }),
  );
}

test('hosted: the owner makes a link, sees it listed once, and revokes it', async ({
  page,
  app,
}) => {
  await signedIn(page);
  let links: object[] = [];
  const posted: unknown[] = [];
  await page.route('**/api/v1/compose/projects', (route) => json(route, { projects: ['reel'] }));
  await page.route('**/api/v1/compose/projects/reel/shares', (route) => {
    if (route.request().method() === 'POST') {
      posted.push(route.request().postDataJSON());
      links = [LINK];
      return json(route, { ...LINK, token: 'svs_secret-token' }, 201);
    }
    return json(route, { shares: links });
  });
  await page.route('**/api/v1/compose/projects/reel/shares/s_1', (route) => {
    links = [{ ...LINK, status: 'revoked', revoked_at: 2 }];
    return json(route, links[0]);
  });
  await openApp(page, app, '#/p/gig.mp4');
  await page.getByTestId('share-button').click();
  await page.getByTestId('share-create').click();
  await expect(page.getByTestId('share-url')).toHaveValue(/\/app\/#\/s\/svs_secret-token$/);
  expect(posted).toEqual([{ role: 'view', expires_in_days: 7 }]);
  await expect(page.getByTestId('share-item')).toHaveCount(1);
  await expect(page.getByTestId('share-list')).not.toContainText('svs_secret-token');
  await page.getByTestId('share-revoke').click();
  await expect(page.getByTestId('share-item')).toHaveAttribute('data-status', 'revoked');
});

test('a link holder sees the project with no sign-in, and an edit link removes a clip with If-Match', async ({
  page,
  app,
}) => {
  const project = {
    name: 'reel',
    revision: 4,
    tracks: [
      {
        index: 1,
        kind: 'video',
        id: 't1',
        clips: [{ id: 'c1', asset: 'a1', source: 'gig.mp4', start: 0, end: 12.5 }],
      },
    ],
  };
  const writes: { ifMatch: string | null; auth: string | null; body: unknown }[] = [];
  await page.route('**/api/v1/share/**', (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith('/share/ops')) {
      writes.push({
        ifMatch: request.headers()['if-match'],
        auth: request.headers()['authorization'],
        body: request.postDataJSON(),
      });
      project.tracks[0].clips = [];
      return json(route, { ok: true });
    }
    if (path.endsWith('/proxy/url')) return json(route, {}, 404);
    return json(route, { role: 'edit', project });
  });
  await page.goto(`${app.baseURL}/app/#/s/svs_tok`);
  await expect(page.getByTestId('share-role-badge')).toHaveText('You can edit');
  await expect(page.getByTestId('shared-clip')).toHaveCount(1);
  await page.getByTestId('shared-remove').click();
  await expect(page.getByTestId('shared-clip')).toHaveCount(0);
  expect(writes).toEqual([
    {
      ifMatch: '"4"',
      auth: 'Bearer svs_tok',
      body: { schema_version: 1, ops: [{ op: 'remove_clip', clip: 'c1' }] },
    },
  ]);
});

test('a revoked or expired link says so', async ({ page, app }) => {
  await page.route('**/api/v1/share/project', (route) => json(route, { detail: 'no' }, 401));
  await page.goto(`${app.baseURL}/app/#/s/svs_old`);
  await expect(page.getByTestId('share-invalid')).toBeVisible();
});
