import type { TranscriptSegmentOut } from '../api/client';

/** Index of the word being spoken at source second `t` (the last word that started by then), or -1 before the first. */
export function wordIndexAt(words: readonly { start: number }[], t: number): number {
  let lo = 0;
  let hi = words.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if ((words[mid]?.start ?? Infinity) <= t) {
      found = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return found;
}

/** The segments whose text contains `query` (case-insensitive); all of them for a blank query. */
export function filterSegments(
  segments: readonly TranscriptSegmentOut[],
  query: string,
): TranscriptSegmentOut[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...segments];
  return segments.filter((s) => s.text.toLowerCase().includes(q));
}
