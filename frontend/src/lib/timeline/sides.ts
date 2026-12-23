/**
 * The edits that treat the picture and the sound of a clip separately (SPL-200): detach, link, unlink, delete one half.
 * They only build operations; the engine decides (docs/edit-ops.md, `detach_audio`, `link_clips`, `unlink_clips`).
 */
import type { ClipOut, ProjectOut } from '../api/client';
import type { Half } from '../state/clipSelection.svelte';
import type { EditOp } from './edits';
import { hasSeparateSound, placedClips } from './links';

/** One entry of the clip menu. */
export interface MenuItem {
  id: string;
  label: string;
  run: () => void;
}

/** One `detach_audio` per clip, each with a given id for the sound (so the same batch can go on to edit it). */
export function detachOps(ids: readonly string[], newId: () => string): EditOp[] {
  return ids.map((clip) => ({ op: 'detach_audio', id: newId(), clip }));
}

export function linkOps(ids: readonly string[]): EditOp[] {
  return ids.length >= 2 ? [{ op: 'link_clips', clips: [...ids] }] : [];
}

export function unlinkOps(ids: readonly string[]): EditOp[] {
  return ids.length ? [{ op: 'unlink_clips', clips: [...ids] }] : [];
}

/** `linked: false` on the ops of an edit that follow clip links, for when the linked-selection toggle is off. */
export function aloneOps(ops: readonly EditOp[]): EditOp[] {
  const follows = new Set(['trim_clip', 'move_clip', 'place_clip', 'split_clip', 'remove_clip']);
  return ops.map((op) => (follows.has(op.op) ? { ...op, linked: false } : op));
}

export interface Deletion {
  ops: EditOp[];
  /** What happened, for the announcement and the toast. */
  note: string;
}

/**
 * Delete the selected clips. Whole clips go with their linked clips (the engine carries a remove over). Picking the
 * sound alone (an audio-track clip without its picture, or the audio half of a main-track clip) deletes only the
 * sound: a clip whose sound is not detached yet is detached first, in the same batch, and the new sound clip removed.
 * The picture of a main-track clip cannot go alone (the main track keeps its clips back to back), so picking it
 * deletes the whole clip. `ripple` leaves no hole on a free track (Shift+Delete).
 */
export function deleteOps(
  timeline: ProjectOut | null,
  ids: readonly string[],
  half: (id: string) => Half | null,
  newId: () => string,
  ripple = false,
): Deletion {
  const all = placedClips(timeline);
  const placed = all.filter((p) => ids.includes(p.clip.id));
  const ops: EditOp[] = [];
  const done = new Set<string>();
  let soundOnly = 0;
  for (const { clip, track } of placed) {
    if (done.has(clip.id)) continue;
    const audioHalf = half(clip.id) === 'audio' && track.kind === 'video';
    if (audioHalf && !hasSeparateSound(timeline, clip)) {
      const sound = newId();
      ops.push({ op: 'detach_audio', id: sound, clip: clip.id });
      ops.push({ op: 'remove_clip', clip: sound, linked: false });
      soundOnly += 1;
      continue;
    }
    // Picked without its linked clips: only this one goes (the main track cannot keep a gap, so its clips always go whole).
    const partners = all.filter(
      (p) => !!clip.link && p.clip.link === clip.link && p.clip.id !== clip.id,
    );
    const alone = !track.magnetic && partners.some((p) => !ids.includes(p.clip.id));
    if (alone && track.kind === 'audio') soundOnly += 1;
    // A clip and its linked clips picked together: removing the first removes the others too.
    for (const p of partners) done.add(p.clip.id);
    done.add(clip.id);
    ops.push({
      op: 'remove_clip',
      clip: clip.id,
      ...(ripple && !track.magnetic ? { ripple: true } : {}),
      ...(alone ? { linked: false } : {}),
    });
  }
  const count = ops.filter((o) => o.op === 'remove_clip').length;
  const note =
    soundOnly === count && count > 0
      ? `Deleted the sound of ${count} ${count === 1 ? 'clip' : 'clips'}`
      : `Deleted ${count} ${count === 1 ? 'clip' : 'clips'}`;
  return { ops, note };
}

/** Whether the audio half of this clip can be picked on its own (a picture clip with a sound lane of its own). */
export function isPicture(timeline: ProjectOut | null, clip: ClipOut): boolean {
  return hasSeparateSound(timeline, clip);
}
