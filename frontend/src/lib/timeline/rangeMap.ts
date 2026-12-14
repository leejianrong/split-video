/**
 * Where a range of a recording (seconds of the source, as the Highlights tab has it) is on the timeline. The timeline
 * shows clips: a clip of the same asset covers the source seconds `in_point..out_point` at `start..end`, so a range is
 * on the timeline wherever it overlaps such a clip, and the engine's rules (cuts, reordering) stay in the clips.
 */
export interface MappableClip {
  asset: string;
  in_point: number;
  out_point: number;
  start: number;
  /** Playback speed (1 when absent): the clip lasts `(out_point - in_point) / speed`. */
  speed?: number;
}

export interface TimelineSpan {
  start: number;
  end: number;
}

/** The pieces of the source range `from..to` of `assetId` that the clips show, in timeline seconds, in time order. */
export function sourceToTimeline(
  clips: readonly MappableClip[],
  assetId: string,
  from: number,
  to: number,
): TimelineSpan[] {
  const spans: TimelineSpan[] = [];
  for (const clip of clips) {
    if (clip.asset !== assetId) continue;
    const lo = Math.max(from, clip.in_point);
    const hi = Math.min(to, clip.out_point);
    if (hi <= lo) continue;
    const speed = clip.speed ?? 1;
    spans.push({
      start: clip.start + (lo - clip.in_point) / speed,
      end: clip.start + (hi - clip.in_point) / speed,
    });
  }
  return spans.sort((a, b) => a.start - b.start);
}

/** The source second of `assetId` shown at timeline second `time`, or null when no clip of that asset is there. */
export function timelineToSource(
  clips: readonly MappableClip[],
  assetId: string,
  time: number,
): number | null {
  for (const clip of clips) {
    if (clip.asset !== assetId) continue;
    const speed = clip.speed ?? 1;
    const end = clip.start + (clip.out_point - clip.in_point) / speed;
    if (time >= clip.start && time < end) return clip.in_point + (time - clip.start) * speed;
  }
  return null;
}
