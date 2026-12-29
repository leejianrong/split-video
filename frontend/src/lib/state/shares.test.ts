import { describe, expect, it, vi } from 'vitest';
import { configureClient } from '../api/client';
import { SharedViewStore, ShareStore } from './shares.svelte';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function serve(respond: (request: Request) => Response) {
  const fetchMock = vi.fn(async (request: Request) => respond(request));
  configureClient({ fetch: fetchMock as unknown as typeof fetch, baseUrl: 'http://localhost' });
  return fetchMock;
}

const project = {
  name: 'reel',
  revision: 4,
  tracks: [{ index: 1, kind: 'video', clips: [{ id: 'c1', asset: 'a1', source: 'gig.mp4' }] }],
};

describe('ShareStore (the owner)', () => {
  it('puts the token in the fragment of the link and keeps it out of the list', async () => {
    const link = { id: 's1', role: 'view', prefix: 'svs_abcd', status: 'active', expires_at: 1 };
    const fetchMock = serve((request) =>
      request.method === 'POST'
        ? json({ ...link, token: 'svs_secret' }, 201)
        : json({ shares: [link] }),
    );
    const store = new ShareStore();
    await store.create('reel', 'edit', 3);
    const post = fetchMock.mock.calls[0]![0] as Request;
    expect(await post.json()).toEqual({ role: 'edit', expires_in_days: 3 });
    expect(store.created?.url).toMatch(/\/app\/#\/s\/svs_secret$/);
    expect(store.items).toEqual([link]);
    expect(JSON.stringify(store.items)).not.toContain('svs_secret');
  });
});

describe('SharedViewStore (the link holder)', () => {
  it('sends the token as a bearer header and shows an invalid link as such', async () => {
    const fetchMock = serve(() => json({ detail: 'no' }, 401));
    const store = new SharedViewStore();
    await store.open('svs_gone');
    expect(store.status).toBe('invalid');
    expect((fetchMock.mock.calls[0]![0] as Request).headers.get('Authorization')).toBe(
      'Bearer svs_gone',
    );
  });

  it('edit link: a removal carries If-Match, and a 409 reloads with a message', async () => {
    let conflict = true;
    const fetchMock = serve((request) => {
      const path = new URL(request.url).pathname;
      if (path.endsWith('/share/ops')) {
        return conflict
          ? json({ error: 'revision_conflict', detail: 'stale', current_revision: 5 }, 409)
          : json({ ok: true });
      }
      if (path.endsWith('/proxy/url')) return json({ url: 'https://s3.test/p', direct: true });
      return json({ role: 'edit', project });
    });
    const store = new SharedViewStore();
    await store.open('svs_t');
    expect(store.canEdit).toBe(true);
    expect(store.playUrl).toBe('https://s3.test/p');
    await store.removeClip('svs_t', 'c1');
    const write = fetchMock.mock.calls
      .map((c) => c[0] as Request)
      .find((r) => r.method === 'POST')!;
    expect(write.headers.get('If-Match')).toBe('"4"');
    expect(await write.json()).toEqual({
      schema_version: 1,
      ops: [{ op: 'remove_clip', clip: 'c1' }],
    });
    expect(store.message).toContain('changed while you were looking');
    expect(store.status).toBe('ready');
    conflict = false;
    await store.removeClip('svs_t', 'c1');
    expect(store.message).toBe('');
  });
});
