import { describe, expect, it } from 'vitest';
import { sourceToTimeline, timelineToSource } from './rangeMap';

const clip = (asset: string, in_point: number, out_point: number, start: number) => ({
  asset,
  in_point,
  out_point,
  start,
});

describe('sourceToTimeline', () => {
  it('is the identity for a recording that is one clip', () => {
    expect(sourceToTimeline([clip('a', 0, 100, 0)], 'a', 10, 40)).toEqual([{ start: 10, end: 40 }]);
  });

  it('follows a clip that was cut and moved', () => {
    const clips = [clip('a', 50, 80, 0), clip('a', 0, 30, 30)];
    expect(sourceToTimeline(clips, 'a', 10, 20)).toEqual([{ start: 40, end: 50 }]);
  });

  it('splits a range across two clips and drops the part that is cut away', () => {
    const clips = [clip('a', 0, 20, 0), clip('a', 30, 60, 20)];
    expect(sourceToTimeline(clips, 'a', 15, 40)).toEqual([
      { start: 15, end: 20 },
      { start: 20, end: 30 },
    ]);
  });

  it('ignores other assets and ranges that are not on the timeline', () => {
    expect(sourceToTimeline([clip('b', 0, 100, 0)], 'a', 10, 40)).toEqual([]);
    expect(sourceToTimeline([clip('a', 0, 10, 0)], 'a', 20, 40)).toEqual([]);
  });
});

describe('sourceToTimeline with a clip speed', () => {
  it('divides source seconds by the speed', () => {
    const clips = [{ asset: 'a', in_point: 10, out_point: 30, start: 100, speed: 2 }];
    expect(sourceToTimeline(clips, 'a', 20, 30)).toEqual([{ start: 105, end: 110 }]);
  });
});

describe('timelineToSource', () => {
  const clips = [
    { asset: 'a', in_point: 10, out_point: 20, start: 0 },
    { asset: 'a', in_point: 40, out_point: 50, start: 10, speed: 2 },
  ];
  it('maps a time inside a clip back to its source second', () => {
    expect(timelineToSource(clips, 'a', 3)).toBe(13);
    expect(timelineToSource(clips, 'a', 11)).toBe(42);
  });
  it('is null outside the clips or for another asset', () => {
    expect(timelineToSource(clips, 'a', 16)).toBeNull();
    expect(timelineToSource(clips, 'b', 3)).toBeNull();
  });
});
