import { describe, expect, it } from 'vitest';
import type { ProjectOut } from '../api/client';
import { draftFor } from './draft';

const timeline = {
  tracks: [
    {
      id: 'v1',
      kind: 'video',
      clips: [{ id: 'c1', asset: 'a_1', in_point: 10, out_point: 30, start: 0, end: 10, speed: 2 }],
    },
  ],
} as unknown as ProjectOut;

describe('draftFor', () => {
  it('reads the asset from where the resolver says, at the source time of the playhead', async () => {
    const draft = await draftFor(timeline, 3, async (id) => `https://store/${id}?sig=x`);
    expect(draft).toMatchObject({ url: 'https://store/a_1?sig=x', at: 16, until: 10, rate: 2 });
    expect(draft!.toTimeline(20)).toBe(5);
  });

  it('is null where the main track has no clip', async () => {
    expect(await draftFor(timeline, 50, async () => 'x')).toBeNull();
    expect(await draftFor(null, 0, async () => 'x')).toBeNull();
  });
});
