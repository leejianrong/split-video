import type { ProjectOut } from '../api/client';
import { mainTrack } from '../timeline/lanes';
import type { DraftSource } from './playback.svelte';

/**
 * The main track's own file at `time`, for the draft that plays while a composite chunk renders: the clip under the
 * playhead, read straight from its asset. No overlays, titles or other tracks; null where the main track has no clip.
 * `urlFor` says where to read the asset from: locally `/api/v1/media/asset/{id}` (which supports Range); in a hosted
 * deployment the presigned proxy in object storage (`state/playbackUrls.ts`).
 */
export async function draftFor(
  timeline: ProjectOut | null,
  time: number,
  urlFor: (assetId: string) => Promise<string>,
): Promise<DraftSource | null> {
  const clip = mainTrack(timeline)?.clips.find((c) => c.start <= time && time < c.end);
  if (!clip) return null;
  const speed = clip.speed ?? 1;
  return {
    url: await urlFor(clip.asset),
    at: clip.in_point + (time - clip.start) * speed,
    until: clip.end,
    rate: speed,
    toTimeline: (source) => clip.start + (source - clip.in_point) / speed,
  };
}
