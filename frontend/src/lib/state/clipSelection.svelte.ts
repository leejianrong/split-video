/** Which half of a clip is picked: its picture or its sound. Only a clip whose sound is not detached has two halves. */
export type Half = 'video' | 'audio';

/**
 * The clips selected on the timeline (ux-spec #timeline, Selection). Not part of the project and never sent to the
 * server. The Media tab's library selection (`selection.svelte.ts`) is a separate thing.
 *
 * `linked` is the linked-selection toggle: while it is on, picking a clip also picks the clips linked to it (the
 * picture and its detached sound) and edits are carried over to them by the engine; off, each clip is picked and
 * edited alone. `halves` records, for a clip picked by Alt-click on one of the main track's two lanes, which half.
 */
export class ClipSelectionStore {
  ids = $state<string[]>([]);
  linked = $state(true);
  halves = $state<Record<string, Half>>({});

  /** The clip that last got selected, which the inspector shows when several are. */
  get primary(): string | null {
    return this.ids[this.ids.length - 1] ?? null;
  }

  has(id: string): boolean {
    return this.ids.includes(id);
  }

  /** The half picked of a clip (null: the whole clip, or a clip that is not selected). */
  half(id: string): Half | null {
    return this.ids.length === 1 && this.has(id) ? (this.halves[id] ?? null) : null;
  }

  /** A plain click replaces the selection; Shift-click toggles one in or out of it. */
  select(id: string, additive = false): void {
    if (!additive) {
      this.ids = [id];
      this.halves = {};
    } else this.ids = this.has(id) ? this.ids.filter((x) => x !== id) : [...this.ids, id];
  }

  /** Replace the selection with `ids` (the clip and its linked ones, say). */
  selectAll(ids: readonly string[]): void {
    this.ids = [...ids];
    this.halves = {};
  }

  /** Pick one half of one clip (Alt-click on the main track's picture or sound lane). */
  selectHalf(id: string, half: Half): void {
    this.ids = [id];
    this.halves = { [id]: half };
  }

  toggleLinked(): boolean {
    this.linked = !this.linked;
    return this.linked;
  }

  clear(): void {
    if (this.ids.length) this.ids = [];
    if (Object.keys(this.halves).length) this.halves = {};
  }

  /** Drop ids that are no longer on the timeline (after an edit, a reload or an agent's change). */
  prune(existing: ReadonlySet<string>): void {
    const kept = this.ids.filter((id) => existing.has(id));
    if (kept.length !== this.ids.length) this.ids = kept;
  }
}

export const clipSelection = new ClipSelectionStore();
