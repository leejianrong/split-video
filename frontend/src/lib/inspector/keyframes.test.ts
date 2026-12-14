import { describe, expect, it } from 'vitest';
import type { ClipOut } from '../api/client';
import {
  animatable,
  diamondsOf,
  removeAt,
  retime,
  retimeOps,
  toSource,
  toTimeline,
  upsert,
  valueAt,
} from './keyframes';

const clip = (extra: Partial<ClipOut> = {}): ClipOut =>
  ({
    id: 'c',
    kind: 'media',
    start: 10,
    end: 20,
    duration: 10,
    in_point: 100,
    out_point: 110,
    speed: 1,
    gain: 1,
    x: 0.5,
    y: 0.5,
    scale: 1,
    opacity: 1,
    ...extra,
  }) as ClipOut;

describe('keyframe maths', () => {
  it('converts between timeline and source seconds, with speed', () => {
    const c = clip({ speed: 2, in_point: 100, out_point: 120 });
    expect(toSource(c, 13)).toBe(106);
    expect(toTimeline(c, 106)).toBe(13);
  });

  it('interpolates linearly and holds at the ends', () => {
    const k = [
      { at: 0, value: 0 },
      { at: 10, value: 1 },
    ];
    expect(valueAt(k, 5, 0.5)).toBe(0.5);
    expect(valueAt(k, -3, 0.5)).toBe(0);
    expect(valueAt(k, 30, 0.5)).toBe(1);
    expect(valueAt([], 5, 0.7)).toBe(0.7);
  });

  it('adds sorted, replaces the value at the same moment, and stops at the cap', () => {
    const one = upsert([], 5, 0.2)!;
    const two = upsert(one, 1, 0.9)!;
    expect(two.map((k) => k.at)).toEqual([1, 5]);
    expect(upsert(two, 5.001, 0.4)).toEqual([
      { at: 1, value: 0.9 },
      { at: 5, value: 0.4 },
    ]);
    const full = Array.from({ length: 32 }, (_, i) => ({ at: i, value: 0 }));
    expect(upsert(full, 99, 1)).toBeNull();
  });

  it('keeps a retimed keyframe between its neighbours and at 0 or later', () => {
    const k = [
      { at: 1, value: 0 },
      { at: 4, value: 1 },
      { at: 8, value: 0 },
    ];
    expect(retime(k, 1, 20)[1]!.at).toBe(7.99);
    expect(retime(k, 1, -5)[1]!.at).toBe(1.01);
    expect(retime(k, 0, -5)[0]!.at).toBe(0);
    expect(removeAt(k, 1)).toHaveLength(2);
  });

  it('only offers sound on an audio track and nothing on a title', () => {
    expect(animatable(clip(), 'video').map((p) => p.id)).toEqual([
      'x',
      'y',
      'scale',
      'opacity',
      'volume',
    ]);
    expect(animatable(clip(), 'audio').map((p) => p.id)).toEqual(['volume']);
    expect(animatable(clip({ kind: 'text' }), 'video')).toEqual([]);
  });

  it('merges properties into one diamond per moment and leaves out keyframes outside the clip', () => {
    const c = clip({
      keyframes: {
        x: [
          { at: 102, value: 0.2 },
          { at: 150, value: 0.8 },
        ],
        opacity: [{ at: 102, value: 0 }],
      },
    });
    const d = diamondsOf(c);
    expect(d).toHaveLength(1);
    expect(d[0]).toMatchObject({ at: 102, time: 12, properties: ['x', 'opacity'] });
  });

  it('drags a diamond as one move of every property it carries', () => {
    const c = clip({
      keyframes: {
        x: [
          { at: 102, value: 0.2 },
          { at: 106, value: 0.8 },
        ],
        opacity: [{ at: 102, value: 0 }],
      },
    });
    expect(retimeOps(c, 102, 104)).toEqual([
      {
        op: 'set_keyframes',
        clip: 'c',
        property: 'x',
        keyframes: [
          { at: 104, value: 0.2 },
          { at: 106, value: 0.8 },
        ],
      },
      { op: 'set_keyframes', clip: 'c', property: 'opacity', keyframes: [{ at: 104, value: 0 }] },
    ]);
    expect(retimeOps(c, 102, 102)).toEqual([]);
  });
});
