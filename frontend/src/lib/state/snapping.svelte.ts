/** Whether dragging and trimming snap (ux-spec #timeline: on by default). Alt while dragging turns it off for that drag. */
export class SnappingStore {
  enabled = $state(true);

  toggle(): boolean {
    this.enabled = !this.enabled;
    return this.enabled;
  }
}

export const snapping = new SnappingStore();
