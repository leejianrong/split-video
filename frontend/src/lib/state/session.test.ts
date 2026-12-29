import { afterEach, describe, expect, it, vi } from 'vitest';
import { configureClient, setCsrfToken } from '../api/client';
import { SessionStore } from './session.svelte';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function serve(respond: (request: Request) => Response) {
  const fetchMock = vi.fn(async (request: Request) => respond(request));
  configureClient({ fetch: fetchMock as unknown as typeof fetch, baseUrl: 'http://localhost' });
  return fetchMock;
}

afterEach(() => setCsrfToken(null));

describe('SessionStore', () => {
  it('local mode: the local principal means no sign-in, and no request that could fail', async () => {
    const fetchMock = serve(() => json({ id: 'local', kind: 'local', auth_required: false }));
    const store = new SessionStore();
    expect(store.state.kind).toBe('checking');
    await store.load();
    expect(store.state.kind).toBe('local');
    expect(store.hosted).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1); // only whoami: the sign-in routes are never asked in local mode
  });

  it('a server that is down is treated as local, so the app shows its own error', async () => {
    serve(() => {
      throw new TypeError('failed to fetch');
    });
    const store = new SessionStore();
    await store.load();
    expect(store.state.kind).toBe('local');
  });

  it('hosted and signed out: 401 shows the sign-in screen', async () => {
    serve(() => json({ detail: 'x', error: 'unauthorized' }, 401));
    const store = new SessionStore();
    await store.load();
    expect(store.state.kind).toBe('signed-out');
    expect(store.hosted).toBe(true);
  });

  it('hosted and suspended: a genuine session that the server refuses with 403 account.suspended says so', async () => {
    serve((request) =>
      request.url.endsWith('/whoami')
        ? json({ id: 'u1', kind: 'user', auth_required: true })
        : json(
            {
              detail: 'x',
              code: 'account.suspended',
              message: 'suspended',
              fix: 'ask the operator',
            },
            403,
          ),
    );
    const store = new SessionStore();
    await store.load();
    expect(store.state).toEqual({ kind: 'signed-out', suspended: true });
  });

  it('hosted and signed in: keeps the account and sends the CSRF token on changes; sign out clears it', async () => {
    const requests: Request[] = [];
    serve((request) => {
      requests.push(request);
      if (request.url.endsWith('/whoami'))
        return json({ id: 'u1', kind: 'user', auth_required: true });
      if (request.url.endsWith('/auth/session')) {
        return json({
          account: { id: 'u1', name: 'Ann', email: 'ann@example.test' },
          credential: 'session',
          scopes: ['read', 'write'],
          csrf_token: 'tok',
        });
      }
      return json({ signed_out: true });
    });
    const store = new SessionStore();
    await store.load();
    expect(store.state).toMatchObject({ kind: 'signed-in', account: { name: 'Ann' } });
    await store.signOut();
    expect(requests.at(-1)!.method).toBe('POST');
    expect(requests.at(-1)!.headers.get('X-CSRF-Token')).toBe('tok');
    expect(store.state.kind).toBe('signed-out');
  });

  it('a 401 after signing in (the session ended) goes back to the sign-in screen', async () => {
    serve((request) =>
      request.url.endsWith('/whoami')
        ? json({ id: 'u1', kind: 'user', auth_required: true })
        : json({ account: { id: 'u1' }, credential: 'session', scopes: [], csrf_token: 'tok' }),
    );
    const store = new SessionStore();
    await store.load();
    store.expired();
    expect(store.state.kind).toBe('signed-out');
  });
});
