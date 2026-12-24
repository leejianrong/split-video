<script lang="ts">
  import type { ClipOut } from '../api/client';
  import { clipSelection } from '../state/clipSelection.svelte';
  import ClipView from './ClipView.svelte';
  import type { DragState } from './drag.svelte';
  import type { Lane } from './lanes';
  import { visibleRange, visibleSlice, type View } from './scale';
  import { classification } from '../state/classification.svelte';
  import ClassBands from './ClassBands.svelte';
  import WaveformCanvas from './WaveformCanvas.svelte';

  const BANDS_HEIGHT = 8;

  // One lane row: only the clips that touch the screen (plus a margin) are elements, found with two binary searches
  // on the lane's sorted clips. The lane is a listbox of its clips (ux-spec #accessibility): one clip is in the tab
  // order, arrows move between them (the timeline handles the keys).
  let {
    lane,
    view,
    width,
    drag,
    dropTarget,
    onpress,
    onmove,
    onrelease,
    oncancel,
    onkey,
    onkeyframe,
  }: {
    lane: Lane;
    view: View;
    width: number;
    drag: DragState | null;
    dropTarget: boolean;
    onpress: (
      lane: Lane,
      clip: ClipOut,
      event: PointerEvent,
      kind: 'move' | 'trim-start' | 'trim-end',
    ) => void;
    onmove: (event: PointerEvent) => void;
    onrelease: (event: PointerEvent) => void;
    oncancel: () => void;
    onkey: (lane: Lane, clip: ClipOut, event: KeyboardEvent) => void;
    onkeyframe: (clip: ClipOut, at: number, to: number) => void;
  } = $props();

  /** The drag as one clip draws it: its own, or (group move) a peer's shifted position. */
  function dragOf(id: string): DragState | null {
    if (!drag) return null;
    if (drag.clipId === id) return drag;
    const peer = drag.peers.find((p) => p.clipId === id);
    return peer ? { ...drag, ...peer, dy: 0 } : null;
  }

  /** A clip is drawn selected on a lane unless only the other half of a main-track clip is picked (Alt-click). */
  function pickedHere(clip: ClipOut): boolean {
    if (!clipSelection.has(clip.id)) return false;
    const half = clipSelection.half(clip.id);
    if (!half || !lane.main) return true;
    return (half === 'audio') === (lane.kind === 'main-audio');
  }

  const OVERSCAN_PX = 240;
  const range = $derived(visibleRange(view, width, OVERSCAN_PX));
  const slice = $derived(visibleSlice(lane.clips, range.start, range.end));
  const shown = $derived(lane.clips.slice(slice[0], slice[1]));
  // The dragged clip stays mounted even if the pointer took it out of the window.
  const dragged = $derived(
    drag && drag.laneId === lane.id && !shown.some((c) => c.id === drag.clipId)
      ? lane.clips.find((c) => c.id === drag.clipId)
      : undefined,
  );
  const rendered = $derived(dragged ? [...shown, dragged] : shown);
  const activeId = $derived(
    lane.clips.find((c) => clipSelection.has(c.id) && shown.includes(c))?.id ??
      shown[0]?.id ??
      null,
  );
</script>

<div
  class="lane kind-{lane.kind}"
  class:locked={lane.track.locked}
  class:hidden={lane.track.hidden}
  class:muted={lane.track.muted}
  class:target={dropTarget}
  role="listbox"
  aria-label="{lane.name}{lane.track.locked ? ' (locked)' : ''}"
  aria-orientation="horizontal"
  aria-multiselectable="true"
  style:top="{lane.top}px"
  style:height="{lane.height}px"
  data-testid="lane"
  data-lane-id={lane.id}
  data-kind={lane.kind}
>
  {#if lane.kind === 'main-audio'}
    <WaveformCanvas {lane} {view} {width} reserve={classification.analyzed ? BANDS_HEIGHT : 0} />
    <ClassBands {lane} {view} {width} height={BANDS_HEIGHT} />
  {/if}
  {#each rendered as clip (clip.id)}
    <ClipView
      {lane}
      {clip}
      {view}
      selected={pickedHere(clip)}
      active={clip.id === activeId}
      drag={dragOf(clip.id)}
      visibleFrom={range.start}
      visibleTo={range.end}
      onpress={(event, kind) => onpress(lane, clip, event, kind)}
      {onmove}
      {onrelease}
      {oncancel}
      onkey={(event) => onkey(lane, clip, event)}
      onkeyframe={(at, to) => onkeyframe(clip, at, to)}
    />
  {/each}
  {#if lane.kind === 'music'}
    <!-- Over the clips, which are opaque on this lane; it never takes the pointer. -->
    <WaveformCanvas {lane} {view} {width} overlay />
  {/if}
</div>

<style>
  .lane {
    position: absolute;
    left: 0;
    right: 0;
    box-sizing: border-box;
    border-bottom: 1px solid var(--color-border);
  }

  /* A locked lane is dimmed and hatched so it reads as "not editable" without relying on the icon alone. */
  .locked {
    background-image: repeating-linear-gradient(
      135deg,
      transparent 0 6px,
      color-mix(in srgb, var(--color-text) 4%, transparent) 6px 7px
    );
  }

  .hidden {
    opacity: 0.45;
  }

  .muted :global(canvas) {
    opacity: 0.35;
  }

  .target {
    background: var(--color-accent-subtle);
    box-shadow: inset 0 0 0 1px var(--color-accent);
  }
</style>
