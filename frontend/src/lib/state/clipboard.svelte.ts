import type { ClipboardEntry } from '../timeline/edits';

/**
 * The clips Copy took from the timeline, kept in memory for Paste (ux-spec #timeline, Selection). Not part of the
 * project and never sent anywhere; a reload or another project starts with an empty clipboard.
 */
export class ClipboardStore {
  entries = $state<ClipboardEntry[]>([]);

  get empty(): boolean {
    return this.entries.length === 0;
  }

  set(entries: ClipboardEntry[]): void {
    this.entries = entries;
  }

  clear(): void {
    this.entries = [];
  }
}

export const clipboard = new ClipboardStore();
