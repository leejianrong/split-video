import { describe, expect, it } from 'vitest';
import type { ClipOut, ProjectOut, TrackOut } from '../api/client';
import { buildLanes } from './lanes';
import { hasSeparateSound, linkedWith, menuState, withLinked } from './links';

const clip = (id: string, extra: Partial<ClipOut> = {}): ClipOut =>
  ({
    id,
    source: 'a.mp4',
    asset: 'a_1',
    kind: 'media',
    label: '',
    text: '',
    start: 0,
    end: 10,
    duration: 10,
    link: '',
    ...extra,
  }) as ClipOut;
const track = (id: string, kind: string, magnetic: boolean, clips: ClipOut[]): TrackOut =>
  ({ id, kind, magnetic, clips, locked: false, hidden: false, muted: false }) as TrackOut;
const project = (tracks: TrackOut[]): ProjectOut =>
  ({ name: 'p', revision: 1, duration: 20, tracks }) as ProjectOut;

// v1 has its sound detached (s1, group g); v2 is whole.
const detached = project([
  track('m', 'video', true, [clip('v1', { link: 'g' }), clip('v2', { start: 10, end: 20 })]),
  track('au', 'audio', false, [clip('s1', { link: 'g' })]),
]);

describe('linked clips', () => {
  it('finds the clips linked to one', () => {
    expect(linkedWith(detached, 'v1')).toEqual(['s1']);
    expect(linkedWith(detached, 's1')).toEqual(['v1']);
    expect(linkedWith(detached, 'v2')).toEqual([]);
    expect(withLinked(detached, ['v1', 's1', 'v2'])).toEqual(['v1', 's1', 'v2']);
  });

  it('knows a picture whose sound is its own clip', () => {
    const [v1, v2] = detached.tracks[0]!.clips;
    expect(hasSeparateSound(detached, v1!)).toBe(true);
    expect(hasSeparateSound(detached, v2!)).toBe(false);
  });

  it('keeps a detached sound off the main audio lane and gives it a lane of its own', () => {
    const lanes = buildLanes(detached);
    expect(lanes.map((l) => l.name)).toEqual(['Main · Video', 'Main · Audio', 'Linked audio']);
    expect(lanes[1]!.clips.map((c) => c.id)).toEqual(['v2']);
    expect(lanes[0]!.clips.map((c) => c.id)).toEqual(['v1', 'v2']);
  });

  it('offers what the selection can do', () => {
    const audio = () => true;
    expect(menuState(detached, ['v1'], audio)).toEqual({ detach: [], link: false, unlink: true });
    expect(menuState(detached, ['v2'], audio)).toEqual({
      detach: ['v2'],
      link: false,
      unlink: false,
    });
    expect(menuState(detached, ['v2', 'v1'], audio)).toEqual({
      detach: ['v2'],
      link: true,
      unlink: true,
    });
    expect(menuState(detached, ['v1', 's1'], audio).link).toBe(false); // already one group
    expect(menuState(detached, ['v2'], () => false).detach).toEqual([]); // a recording without sound
  });
});
