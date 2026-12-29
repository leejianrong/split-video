import { describe, expect, it, vi } from 'vitest';
import type { PlaybackUrlOut } from '../api/client';
import { PlaybackUrls, REFRESH_BEFORE_MS, mediaUrl } from './playbackUrls';

const signed = (url: string, expires_in = 900): PlaybackUrlOut => ({
  url,
  direct: true,
  expires_in,
  content_type: 'video/mp4',
});

describe('PlaybackUrls', () => {
  it('local mode plays through the editor and never asks the server for a URL', async () => {
    const fetchUrl = vi.fn();
    const urls = new PlaybackUrls(fetchUrl);
    expect(await urls.resolve('a1', { hosted: false, hasProxy: true })).toBe(mediaUrl('a1'));
    expect(fetchUrl).not.toHaveBeenCalled();
  });

  it('hosted without a proxy yet plays the original through the API', async () => {
    const fetchUrl = vi.fn();
    const urls = new PlaybackUrls(fetchUrl);
    expect(await urls.resolve('a1', { hosted: true, hasProxy: false })).toBe(mediaUrl('a1'));
    expect(fetchUrl).not.toHaveBeenCalled();
  });

  it('hosted with a proxy plays the presigned URL, cached until it is close to expiring', async () => {
    let clock = 0;
    const fetchUrl = vi
      .fn<(id: string) => Promise<PlaybackUrlOut>>()
      .mockResolvedValueOnce(signed('https://store/a1?sig=1'))
      .mockResolvedValueOnce(signed('https://store/a1?sig=2'));
    const urls = new PlaybackUrls(fetchUrl, () => clock);
    const opts = { hosted: true, hasProxy: true };
    expect(await urls.resolve('a1', opts)).toBe('https://store/a1?sig=1');
    clock = 900_000 - REFRESH_BEFORE_MS - 1; // still comfortably valid
    expect(await urls.resolve('a1', opts)).toBe('https://store/a1?sig=1');
    expect(fetchUrl).toHaveBeenCalledTimes(1);
    clock = 900_000 - REFRESH_BEFORE_MS + 1; // about to expire: ask again
    expect(await urls.resolve('a1', opts)).toBe('https://store/a1?sig=2');
    expect(fetchUrl).toHaveBeenCalledTimes(2);
  });

  it('asks once for concurrent callers, and per asset', async () => {
    const fetchUrl = vi.fn(async (id: string) => signed(`https://store/${id}`));
    const urls = new PlaybackUrls(fetchUrl);
    const opts = { hosted: true, hasProxy: true };
    const both = await Promise.all([urls.resolve('a1', opts), urls.resolve('a1', opts)]);
    expect(both).toEqual(['https://store/a1', 'https://store/a1']);
    await urls.resolve('a2', opts);
    expect(fetchUrl).toHaveBeenCalledTimes(2);
  });

  it('falls back to the API route when the lookup fails (a 404 before the proxy job ran)', async () => {
    const urls = new PlaybackUrls(async () => {
      throw new Error('404');
    });
    expect(await urls.resolve('a1', { hosted: true, hasProxy: true })).toBe(mediaUrl('a1'));
  });

  it('does not cache an API path, which has no expiry', async () => {
    const fetchUrl = vi.fn(async (): Promise<PlaybackUrlOut> => ({
      url: '/api/v1/assets/a1/proxy',
      direct: false,
      expires_in: null,
      content_type: 'video/mp4',
    }));
    const urls = new PlaybackUrls(fetchUrl);
    await urls.resolve('a1', { hosted: true, hasProxy: true });
    await urls.resolve('a1', { hosted: true, hasProxy: true });
    expect(fetchUrl).toHaveBeenCalledTimes(2);
  });
});
