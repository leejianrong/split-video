/**
 * The selection actions that more than one place offers (the toolbar, the keys and the clip menu): delete, detach the
 * sound, link and unlink. Each turns the selection into engine operations (`sides.ts`) and sends them as one batch.
 */
import { announce } from '../a11y/announce';
import type { ClipOut } from '../api/client';
import { assets } from '../state/assets.svelte';
import { clipSelection } from '../state/clipSelection.svelte';
import { reportEditError } from '../state/editErrors';
import { project } from '../state/project.svelte';
import { toasts } from '../state/toasts.svelte';
import { newClipId, type EditOp } from './edits';
import { menuState, type MenuState } from './links';
import { deleteOps, detachOps, linkOps, unlinkOps } from './sides';

async function send(ops: EditOp[], done: string): Promise<boolean> {
  if (!ops.length) return false;
  const ok = await project.applyOps(ops);
  if (ok) announce(done);
  else if (project.editError) reportEditError();
  return ok;
}

/** Whether the recording of a clip has sound (unknown counts as yes: the engine refuses what cannot be detached). */
export function clipHasAudio(clip: ClipOut): boolean {
  return assets.byId(clip.asset || null)?.has_audio ?? true;
}

/** What the clip menu offers for the clips selected now. */
export function selectionMenu(): MenuState {
  return menuState(project.timeline, clipSelection.ids, clipHasAudio);
}

/** Delete the selected clips; a picked half goes alone (see `deleteOps`). `ripple`: close the gap on a free track. */
export async function deleteSelection(ripple = false): Promise<void> {
  if (!clipSelection.ids.length) {
    toasts.show({ kind: 'warning', message: 'Select a clip first, then delete.' });
    return;
  }
  const { ops, note } = deleteOps(
    project.timeline,
    clipSelection.ids,
    (id) => clipSelection.half(id),
    newClipId,
    ripple,
  );
  if (await send(ops, note)) clipSelection.clear();
}

/** Give the sound of the picked video clips a clip of its own, and pick the pictures with their sounds. */
export async function detachSelection(ids: readonly string[] = clipSelection.ids): Promise<void> {
  const targets = menuState(project.timeline, ids, clipHasAudio).detach;
  if (!targets.length) return;
  const ops = detachOps(targets, newClipId);
  const sounds = ops.map((op) => op.id as string);
  const count = targets.length;
  if (await send(ops, `Detached the audio of ${count} ${count === 1 ? 'clip' : 'clips'}`)) {
    clipSelection.selectAll([...targets, ...sounds]);
  }
}

export async function linkSelection(): Promise<void> {
  const ids = clipSelection.ids;
  if (await send(linkOps(ids), `Linked ${ids.length} clips`)) {
    clipSelection.selectAll(ids);
  }
}

export async function unlinkSelection(): Promise<void> {
  const ids = clipSelection.ids;
  if (await send(unlinkOps(ids), 'Unlinked the selected clips')) clipSelection.selectAll(ids);
}
