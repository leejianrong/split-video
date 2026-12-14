/**
 * Audio-class bands: the engine's classification regions (seconds of the recording, one winning class each) placed on
 * the timeline through the clips that show the recording, so cuts, reordering and speed are respected.
 */
import { visibleSlice } from './scale';
import type { MappableClip } from './rangeMap';

/** The classes that get a colour, in legend order. Silence/other is drawn as blank space, as the engine does. */
export const BUCKETS = [
  { id: 'music', label: 'Music' },
  { id: 'singing', label: 'Singing' },
  { id: 'speech', label: 'Speech' },
  { id: 'applause_crowd', label: 'Applause / crowd' },
  { id: 'laughter', label: 'Laughter' },
] as const;

export interface Region {
  start: number;
  end: number;
  bucket: string;
}

export interface Band {
  bucket: string;
  /** Timeline seconds. */
  start: number;
  end: number;
}

/** The bands of `regions` (sorted by time) for the timeline span `t0..t1`, across the clips of `assetId`. */
export function bandsOnTimeline(
  regions: readonly Region[],
  clips: readonly MappableClip[],
  assetId: string,
  t0: number,
  t1: number,
): Band[] {
  const bands: Band[] = [];
  const known = new Set<string>(BUCKETS.map((b) => b.id));
  for (const clip of clips) {
    if (clip.asset !== assetId) continue;
    const speed = clip.speed ?? 1;
    const clipEnd = clip.start + (clip.out_point - clip.in_point) / speed;
    if (clipEnd <= t0 || clip.start >= t1) continue;
    const [lo, hi] = visibleSlice(regions, clip.in_point, clip.out_point);
    for (const region of regions.slice(lo, hi)) {
      if (!known.has(region.bucket)) continue;
      const a = Math.max(region.start, clip.in_point);
      const b = Math.min(region.end, clip.out_point);
      if (b <= a) continue;
      bands.push({
        bucket: region.bucket,
        start: clip.start + (a - clip.in_point) / speed,
        end: clip.start + (b - clip.in_point) / speed,
      });
    }
  }
  return bands;
}
