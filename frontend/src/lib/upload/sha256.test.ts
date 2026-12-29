import { describe, expect, it } from 'vitest';
import { Sha256, hashSliceable } from './sha256';

const enc = (text: string) => new TextEncoder().encode(text);
const hexOf = async (bytes: Uint8Array) =>
  Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes as BufferSource)), (b) =>
    b.toString(16).padStart(2, '0'),
  ).join('');

describe('Sha256', () => {
  it('matches the standard vectors', () => {
    expect(new Sha256().hex()).toBe(
      'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    );
    expect(new Sha256().update(enc('abc')).hex()).toBe(
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    );
    expect(
      new Sha256().update(enc('abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq')).hex(),
    ).toBe('248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1');
  });

  it('gives the same digest however the input is cut up, and equals Web Crypto', async () => {
    const data = new Uint8Array(1000 + 17).map((_, i) => (i * 31 + 7) % 256);
    const expected = await hexOf(data);
    for (const step of [1, 7, 55, 56, 63, 64, 65, 128, 999, 1017]) {
      const hasher = new Sha256();
      for (let at = 0; at < data.length; at += step) hasher.update(data.subarray(at, at + step));
      expect(hasher.hex(), `step ${step}`).toBe(expected);
    }
  });

  it('pads correctly around the block boundary (55, 56 and 64 bytes)', async () => {
    for (const n of [55, 56, 57, 63, 64, 65, 119, 120]) {
      const data = new Uint8Array(n).fill(0x61);
      expect(new Sha256().update(data).hex(), `${n} bytes`).toBe(await hexOf(data));
    }
  });
});

describe('hashSliceable', () => {
  it('reads a file a chunk at a time, reports progress, and can be cancelled', async () => {
    const data = new Uint8Array(100_000).map((_, i) => i % 251);
    const file = new File([data], 'gig.mp4');
    const reads: number[] = [];
    const spy = {
      size: file.size,
      slice: (a: number, b: number) => {
        reads.push(b - a);
        return file.slice(a, b);
      },
    };
    const seen: number[] = [];
    const digest = await hashSliceable(spy, { chunk: 30_000, onProgress: (d) => seen.push(d) });
    expect(digest).toBe(await hexOf(data));
    expect(reads).toEqual([30_000, 30_000, 30_000, 10_000]); // never more than a chunk in memory
    expect(seen).toEqual([30_000, 60_000, 90_000, 100_000]);

    const stop = new AbortController();
    stop.abort();
    await expect(hashSliceable(spy, { signal: stop.signal })).rejects.toMatchObject({
      name: 'AbortError',
    });
  });
});
