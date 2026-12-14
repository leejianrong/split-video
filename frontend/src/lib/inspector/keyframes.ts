/**
 * Keyframe maths for the inspector and the timeline: pure, no DOM, no store. The engine owns the rules (`set_keyframes`:
 * at most 32 per property, `at` strictly increasing from 0, values inside the property's range, linear in between);
 * these helpers only build the lists the UI sends and keep a drag inside the neighbours so the engine does not refuse.
 * `at` is seconds into the source, like `in` and `out`, so a keyframe stays with its picture when a clip is trimmed.
 */
import type { ClipOut } from '../api/client';

export type KeyframeProperty = 'x' | 'y' | 'scale' | 'opacity' | 'volume';

export interface Keyframe {
  at: number;
  value: number;
}

export interface KeyframeSpec {
  id: KeyframeProperty;
  label: string;
  /** The engine's range for the value. */
  min: number;
  max: number;
}

export const KEYFRAME_PROPERTIES: readonly KeyframeSpec[] = [
  { id: 'x', label: 'Position X', min: 0, max: 1 },
  { id: 'y', label: 'Position Y', min: 0, max: 1 },
  { id: 'scale', label: 'Scale', min: 0.05, max: 4 },
  { id: 'opacity', label: 'Opacity', min: 0, max: 1 },
  { id: 'volume', label: 'Volume', min: 0, max: 4 },
];

/** The engine's cap per property. */
export const MAX_KEYFRAMES = 32;

/** Two keyframes closer than this are the same moment. */
const SAME = 0.005;
/** The gap kept between neighbours when one is dragged, so `at` stays strictly increasing. */
const GAP = 0.01;

const ms = (n: number): number => Math.round(n * 1000) / 1000;

/** The properties a clip can animate: sound on any media clip, picture only on a video track. */
export function animatable(clip: ClipOut, trackKind: string): KeyframeSpec[] {
  if (clip.kind !== 'media') return [];
  return KEYFRAME_PROPERTIES.filter((p) => (trackKind === 'video' ? true : p.id === 'volume'));
}

export function keyframesOf(clip: ClipOut, property: KeyframeProperty): Keyframe[] {
  return [...(clip.keyframes?.[property] ?? [])].sort((a, b) => a.at - b.at);
}

/** The value the property has when no keyframe is set. */
export function staticValue(clip: ClipOut, property: KeyframeProperty): number {
  return property === 'volume' ? clip.gain : clip[property];
}

/** Timeline seconds to seconds into the source. */
export function toSource(clip: ClipOut, time: number): number {
  return ms(clip.in_point + (time - clip.start) * (clip.speed ?? 1));
}

/** Seconds into the source to timeline seconds. */
export function toTimeline(clip: ClipOut, at: number): number {
  return clip.start + (at - clip.in_point) / (clip.speed ?? 1);
}

/** Linear between keyframes, held before the first and after the last; `fallback` with none. */
export function valueAt(keyframes: readonly Keyframe[], at: number, fallback: number): number {
  const first = keyframes[0];
  const last = keyframes[keyframes.length - 1];
  if (!first || !last) return fallback;
  if (at <= first.at) return first.value;
  if (at >= last.at) return last.value;
  const i = keyframes.findIndex((k) => k.at >= at);
  const [a, b] = [keyframes[i - 1]!, keyframes[i]!];
  return a.value + ((b.value - a.value) * (at - a.at)) / (b.at - a.at);
}

const round = (n: number): number => Math.round(n * 10000) / 10000;

/** Add a keyframe, or set the value of the one at that moment. Null when the cap is reached. */
export function upsert(
  keyframes: readonly Keyframe[],
  at: number,
  value: number,
): Keyframe[] | null {
  const existing = keyframes.findIndex((k) => Math.abs(k.at - at) < SAME);
  if (existing >= 0) {
    return keyframes.map((k, i) => (i === existing ? { at: k.at, value: round(value) } : k));
  }
  if (keyframes.length >= MAX_KEYFRAMES) return null;
  return [...keyframes, { at: Math.max(0, ms(at)), value: round(value) }].sort(
    (a, b) => a.at - b.at,
  );
}

export function removeAt(keyframes: readonly Keyframe[], index: number): Keyframe[] {
  return keyframes.filter((_, i) => i !== index);
}

/** Where keyframe `index` may go: after the one before it and before the one after it, never before 0. */
export function retimeLimits(
  keyframes: readonly Keyframe[],
  index: number,
): { min: number; max: number } {
  const before = keyframes[index - 1];
  const after = keyframes[index + 1];
  return {
    min: before ? before.at + GAP : 0,
    max: after ? after.at - GAP : Number.POSITIVE_INFINITY,
  };
}

/** Move keyframe `index` to `at`, clamped to its neighbours. */
export function retime(keyframes: readonly Keyframe[], index: number, at: number): Keyframe[] {
  const { min, max } = retimeLimits(keyframes, index);
  const next = ms(Math.min(Math.max(at, min), max));
  return keyframes.map((k, i) => (i === index ? { at: next, value: k.value } : k));
}

export function keyframeOp(
  clipId: string,
  property: KeyframeProperty,
  keyframes: readonly Keyframe[],
) {
  return { op: 'set_keyframes', clip: clipId, property, keyframes: [...keyframes] };
}

/** One diamond on the clip: a moment (source seconds) at which at least one property has a keyframe. */
export interface Diamond {
  at: number;
  /** Timeline seconds. */
  time: number;
  properties: KeyframeProperty[];
}

/** The moments with keyframes, merged across properties, that fall inside the part of the clip that plays. */
export function diamondsOf(clip: ClipOut): Diamond[] {
  const found: Diamond[] = [];
  for (const spec of KEYFRAME_PROPERTIES) {
    for (const k of keyframesOf(clip, spec.id)) {
      const time = toTimeline(clip, k.at);
      if (time < clip.start - 1e-6 || time > clip.end + 1e-6) continue;
      const same = found.find((d) => Math.abs(d.at - k.at) < SAME);
      if (same) same.properties.push(spec.id);
      else found.push({ at: k.at, time, properties: [spec.id] });
    }
  }
  return found.sort((a, b) => a.at - b.at);
}

/**
 * The ops that drag a diamond from `at` to `to` (source seconds): every property that has a keyframe at that moment
 * moves with it, clamped so none passes its neighbour. Empty when nothing would change.
 */
export function retimeOps(clip: ClipOut, at: number, to: number) {
  const moves = KEYFRAME_PROPERTIES.flatMap((spec) => {
    const list = keyframesOf(clip, spec.id);
    const index = list.findIndex((k) => Math.abs(k.at - at) < SAME);
    return index < 0 ? [] : [{ spec, list, index }];
  });
  if (!moves.length) return [];
  // One shared amount for the whole diamond: the tightest limit of any property it carries.
  const low = Math.max(...moves.map((m) => retimeLimits(m.list, m.index).min));
  const high = Math.min(...moves.map((m) => retimeLimits(m.list, m.index).max));
  const target = ms(Math.min(Math.max(to, low), high));
  if (Math.abs(target - at) < 0.0005) return [];
  return moves.map((m) => keyframeOp(clip.id, m.spec.id, retime(m.list, m.index, target)));
}
