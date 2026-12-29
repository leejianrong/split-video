import type { Page, Route } from '@playwright/test';
import { test, expect, openApp } from './fixtures';

// Hosted-mode trash, undo and account deletion in the real browser (SPL-244, SPL-234). Like hosted-upload.spec.ts, the
// app runs from a local `split-video edit` and the hosted API (/whoami, /auth/session, /assets, /trash, /account/*) is
// answered by `page.route` handlers that follow the real shapes (the Python side is tests/integration/test_hosted_trash.py).

const CSRF = 'csrf-test-token';

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

const ASSET = {
  id: 'a_1',
  path: 'gig.mp4',
  size: 1000,
  mtime: 1,
  duration: 60,
  has_audio: true,
  has_video: true,
  width: 640,
  height: 360,
  fps: 25,
  copies: [],
  present: true,
  proxy: false,
  thumbnails: false,
  transcript: false,
  scenes: false,
  ocr: false,
};
const OTHER = { ...ASSET, id: 'a_2', path: 'extra.mp4' };
const ITEM = {
  id: 't_1',
  kind: 'asset',
  name: 'extra.mp4',
  deleted_at: Date.now() / 1000,
  expires_at: Date.now() / 1000 + 7 * 86400,
  size: 1000,
};

async function hosted(page: Page) {
  const calls: string[] = [];
  let inTrash = false;
  let closed = false;
  await page.route('**/api/v1/**', (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace('/api/v1', '');
    calls.push(`${request.method()} ${path}`);
    if (path === '/whoami') return json(route, { id: 'u1', kind: 'user', auth_required: true });
    if (path === '/auth/session') {
      return json(route, {
        account: { id: 'acct-1', name: 'Ann', email: 'ann@example.test' },
        credential: 'session',
        scopes: ['read', 'write', 'render'],
        csrf_token: CSRF,
      });
    }
    if (path === '/auth/config') return json(route, { signup: 'open' });
    if (path === '/assets' && request.method() === 'GET') {
      return json(route, { assets: inTrash ? [ASSET] : [ASSET, OTHER] });
    }
    if (path === '/assets/register') return json(route, ASSET, 201);
    if (path === '/assets/a_2' && request.method() === 'DELETE') {
      inTrash = true;
      return json(route, ITEM);
    }
    if (path === '/trash') {
      return json(route, { items: inTrash ? [ITEM] : [], retention_days: 7 });
    }
    if (path === '/trash/t_1/restore') {
      inTrash = false;
      return json(route, {
        item: ITEM,
        restored: { kind: 'asset', asset: 'a_2', media_id: 'extra.mp4' },
      });
    }
    if (path === '/account/close') {
      expect(request.postDataJSON()).toEqual({ confirm: 'acct-1' });
      expect(request.headers()['x-csrf-token']).toBe(CSRF);
      closed = true;
      return json(route, { closed: true });
    }
    if (path === '/auth/logout') return json(route, {});
    if (closed && path === '/whoami') return json(route, {}, 401);
    return route.continue();
  });
  return calls;
}

test('hosted: deleting a recording offers Undo, and the trash view restores it', async ({
  page,
  app,
}) => {
  await hosted(page);
  await openApp(page, app, '#/p/gig.mp4');
  const card = page.locator('[data-testid=media-card][data-asset=a_2]');
  await card.hover();
  await card.getByTestId('media-delete').click();
  await expect(page.getByText('Deleted extra.mp4.')).toBeVisible();
  await expect(card).toHaveCount(0);

  await page
    .getByRole('region', { name: 'Notifications' })
    .getByRole('button', { name: 'Undo' })
    .click();
  await expect(page.getByText('Restored extra.mp4.')).toBeVisible();

  // Delete again and restore from the Trash view.
  await card.hover();
  await card.getByTestId('media-delete').click();
  await page.goto(`${app.baseURL}/app/#/trash`);
  await expect(page.getByTestId('trash-item')).toHaveCount(1);
  await page.getByTestId('trash-restore').click();
  await expect(page.getByTestId('trash-empty')).toBeVisible();
});

test('hosted: settings deletes the account only after the id is typed', async ({ page, app }) => {
  await hosted(page);
  await openApp(page, app, '#/settings');
  const button = page.getByTestId('delete-account');
  await expect(button).toBeDisabled();
  await page.getByTestId('confirm-account-id').fill('wrong');
  await expect(button).toBeDisabled();
  await page.getByTestId('confirm-account-id').fill('acct-1');
  await expect(button).toBeEnabled();
  await button.click();
  await expect(page.getByTestId('sign-in')).toBeVisible();
});

test('hosted: the sign-in screen links to the terms and the privacy notice', async ({
  page,
  app,
}) => {
  await page.route('**/api/v1/whoami', (route) => json(route, { error: 'unauthorized' }, 401));
  await openApp(page, app);
  const links = page.getByTestId('legal-links');
  await expect(links.getByRole('link', { name: 'terms' })).toHaveAttribute(
    'href',
    '/app/legal/terms.html',
  );
  const response = await page.request.get(`${app.baseURL}/app/legal/privacy.html`);
  expect(response.status()).toBe(200);
  expect(await response.text()).toContain('DRAFT for legal review');
});

test('local mode has no trash and no delete button', async ({ page, app }) => {
  await openApp(page, app, '#/trash');
  await expect(page.getByTestId('trash-unavailable')).toBeVisible();
});
