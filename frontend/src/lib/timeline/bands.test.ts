import { describe, expect, it } from 'vitest';
import { bandsOnTimeline } from './bands';

const regions = [
  { start: 0, end: 10, bucket: 'speech' },
  { start: 10, end: 20, bucket: 'silence_other' },
  { start: 20, end: 60, bucket: 'music' },
];

describe('bandsOnTimeline', () => {
  it('maps regions through a clip and trims them to it', () => {
    const clips = [{ asset: 'a', in_point: 5, out_point: 30, start: 100 }];
    expect(bandsOnTimeline(regions, clips, 'a', 0, 1000)).toEqual([
      { bucket: 'speech', start: 100, end: 105 },
      { bucket: 'music', start: 115, end: 125 },
    ]);
  });
  it('follows speed and ignores other assets and silence', () => {
    const clips = [
      { asset: 'a', in_point: 20, out_point: 60, start: 0, speed: 2 },
      { asset: 'b', in_point: 0, out_point: 10, start: 20 },
    ];
    expect(bandsOnTimeline(regions, clips, 'a', 0, 1000)).toEqual([
      { bucket: 'music', start: 0, end: 20 },
    ]);
  });
  it('skips clips outside the span', () => {
    const clips = [{ asset: 'a', in_point: 0, out_point: 10, start: 500 }];
    expect(bandsOnTimeline(regions, clips, 'a', 0, 100)).toEqual([]);
  });
});
