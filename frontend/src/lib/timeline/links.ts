/**
 * Linked clips on the timeline (SPL-199): which clips belong together, and what the menu and the keys may do with
 * them. Reading only: that two clips are linked, and what an edit of one does to the other, is the engine's
 * (docs/edit-ops.md, Linked clips).
 */
import type { ClipOut, ProjectOut, TrackOut } from '../api/client';

/** Every clip of the project with the track it is on. */
export function placedClips(
  timeline: ProjectOut | null,
): { clip: ClipOut; track: TrackOut; main: boolean }[] {
  if (!timeline) return [];
  const main = timeline.tracks.find((t) => t.kind === 'video');
  return timeline.tracks.flatMap((track) =>
    track.clips.map((clip) => ({ clip, track, main: track === main })),
  );
}

/** The ids of the clips linked to `id` (not `id` itself). */
export function linkedWith(timeline: ProjectOut | null, id: string): string[] {
  const all = placedClips(timeline);
  const link = all.find((p) => p.clip.id === id)?.clip.link;
  if (!link) return [];
  return all.filter((p) => p.clip.link === link && p.clip.id !== id).map((p) => p.clip.id);
}

/** `ids` and every clip linked to one of them, each once. */
export function withLinked(timeline: ProjectOut | null, ids: readonly string[]): string[] {
  return [...new Set(ids.flatMap((id) => [id, ...linkedWith(timeline, id)]))];
}

/** Whether the sound of a video clip is a clip of its own on an audio track (so the main lane has none to show). */
export function hasSeparateSound(timeline: ProjectOut | null, clip: ClipOut): boolean {
  if (!clip.link) return false;
  return placedClips(timeline).some(
    (p) => p.track.kind === 'audio' && p.clip.link === clip.link && p.clip.id !== clip.id,
  );
}

/** What the clip menu offers for the selected clips. `hasAudio(clip)`: whether the clip's recording has sound. */
export interface MenuState {
  detach: string[];
  link: boolean;
  unlink: boolean;
}

export function menuState(
  timeline: ProjectOut | null,
  ids: readonly string[],
  hasAudio: (clip: ClipOut) => boolean,
): MenuState {
  const picked = placedClips(timeline).filter((p) => ids.includes(p.clip.id));
  const detach = picked
    .filter(
      (p) =>
        p.track.kind === 'video' &&
        !p.track.locked &&
        p.clip.kind === 'media' &&
        hasAudio(p.clip) &&
        !hasSeparateSound(timeline, p.clip),
    )
    .map((p) => p.clip.id);
  const media = picked.filter((p) => p.clip.kind === 'media');
  const groups = new Set(media.map((p) => p.clip.link || p.clip.id));
  return {
    detach,
    link: media.length >= 2 && groups.size > 1,
    unlink: picked.some((p) => !!p.clip.link),
  };
}
