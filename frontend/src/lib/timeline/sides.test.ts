import { describe, expect, it } from 'vitest';
import type { ClipOut, ProjectOut, TrackOut } from '../api/client';
import type { Half } from '../state/clipSelection.svelte';
import { aloneOps, deleteOps, detachOps, linkOps, unlinkOps } from './sides';

const clip = (id: string, extra: Partial<ClipOut> = {}): ClipOut =>
  ({
    id,
    source: 'a.mp4',
    kind: 'media',
    start: 0,
    end: 10,
    duration: 10,
    link: '',
    ...extra,
  }) as ClipOut;
const track = (id: string, kind: string, magnetic: boolean, clips: ClipOut[]): TrackOut =>
  ({ id, kind, magnetic, clips, locked: false, hidden: false, muted: false }) as TrackOut;
const timeline = (tracks: TrackOut[]): ProjectOut =>
  ({ name: 'p', revision: 1, duration: 20, tracks }) as ProjectOut;

const whole = timeline([
  track('m', 'video', true, [clip('v1'), clip('v2', { start: 10, end: 20 })]),
  track('ov', 'video', false, [clip('o1', { link: 'h' }), clip('o2', { link: 'h' })]),
  track('au', 'audio', false, [clip('s1', { link: 'g' })]),
]);
const noHalf = () => null;
let n = 0;
const newId = () => `n${++n}`;

describe('detach, link, unlink', () => {
  it('builds one op per clip, with ids the batch can use', () => {
    n = 0;
    expect(detachOps(['v1', 'v2'], newId)).toEqual([
      { op: 'detach_audio', id: 'n1', clip: 'v1' },
      { op: 'detach_audio', id: 'n2', clip: 'v2' },
    ]);
    expect(linkOps(['a', 'b'])).toEqual([{ op: 'link_clips', clips: ['a', 'b'] }]);
    expect(linkOps(['a'])).toEqual([]);
    expect(unlinkOps(['a'])).toEqual([{ op: 'unlink_clips', clips: ['a'] }]);
  });

  it('sends only the edits that follow links as "alone" when linked selection is off', () => {
    expect(
      aloneOps([
        { op: 'trim_clip', clip: 'a', out: 3 },
        { op: 'add_clip', asset: 'x' },
      ]),
    ).toEqual([
      { op: 'trim_clip', clip: 'a', out: 3, linked: false },
      { op: 'add_clip', asset: 'x' },
    ]);
  });
});

describe('deleteOps', () => {
  it('deletes a whole clip with a plain remove (the engine takes its linked clips along)', () => {
    expect(deleteOps(whole, ['v1'], noHalf, newId).ops).toEqual([
      { op: 'remove_clip', clip: 'v1' },
    ]);
  });

  it('deletes the audio half of a clip by detaching it and removing the new sound', () => {
    n = 0;
    const half = (id: string): Half | null => (id === 'v2' ? 'audio' : null);
    const done = deleteOps(whole, ['v2'], half, newId);
    expect(done.ops).toEqual([
      { op: 'detach_audio', id: 'n1', clip: 'v2' },
      { op: 'remove_clip', clip: 'n1', linked: false },
    ]);
    expect(done.note).toBe('Deleted the sound of 1 clip');
  });

  it('deletes a sound picked without its picture alone', () => {
    const done = deleteOps(
      timeline([
        track('m', 'video', true, [clip('v1', { link: 'g' })]),
        track('au', 'audio', false, [clip('s1', { link: 'g' })]),
      ]),
      ['s1'],
      noHalf,
      newId,
    );
    expect(done.ops).toEqual([{ op: 'remove_clip', clip: 's1', linked: false }]);
    expect(done.note).toBe('Deleted the sound of 1 clip');
  });

  it('removes a linked pair picked together once, and a picture alone on a free track alone', () => {
    expect(deleteOps(whole, ['o1', 'o2'], noHalf, newId).ops).toEqual([
      { op: 'remove_clip', clip: 'o1' },
    ]);
    expect(deleteOps(whole, ['o1'], noHalf, newId).ops).toEqual([
      { op: 'remove_clip', clip: 'o1', linked: false },
    ]);
  });

  it('asks for a ripple on a free track only when told to', () => {
    expect(deleteOps(whole, ['s1'], noHalf, newId, true).ops).toEqual([
      { op: 'remove_clip', clip: 's1', ripple: true },
    ]);
  });
});
