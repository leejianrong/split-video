<script lang="ts">
  import type { ClipOut } from '../api/client';
  import { formatClock, formatLength } from '../format';
  import Icon from '../ui/icons/Icon.svelte';
  import type { DragState } from './drag.svelte';
  import Filmstrip from './Filmstrip.svelte';
  import { diamondsOf, toSource as sourceAt } from '../inspector/keyframes';
  import { clipName, clipTone, type Lane } from './lanes';
  import { timeToX, type View } from './scale';

  // One clip box on a lane: a labelled, coloured rectangle at `start * pxPerSecond - scrollLeft`, with a filmstrip on
  // the main video track and a handle on each edge to trim. The press / move / release callbacks belong to the
  // timeline, which runs one drag at a time; the box only draws what the drag says (`drag`).
  let {
    lane,
    clip,
    view,
    selected,
    active,
    drag,
    visibleFrom,
    visibleTo,
    onpress,
    onmove,
    onrelease,
    oncancel,
    onkey,
    onkeyframe,
  }: {
    lane: Lane;
    clip: ClipOut;
    view: View;
    selected: boolean;
    /** The one clip of the lane that is in the tab order (roving tabindex). */
    active: boolean;
    drag: DragState | null;
    /** The on-screen part of the timeline, in seconds. */
    visibleFrom: number;
    visibleTo: number;
    onpress: (event: PointerEvent, kind: 'move' | 'trim-start' | 'trim-end') => void;
    onmove: (event: PointerEvent) => void;
    onrelease: (event: PointerEvent) => void;
    oncancel: () => void;
    onkey: (event: KeyboardEvent) => void;
    /** A keyframe diamond was dragged from source second `at` to `to`. */
    onkeyframe: (at: number, to: number) => void;
  } = $props();

  const audio = $derived(lane.kind === 'main-audio');
  const locked = $derived(lane.track.locked);
  const start = $derived(drag ? drag.start : clip.start);
  const end = $derived(drag ? drag.end : clip.end);
  const left = $derived(timeToX(start, view));
  const width = $derived(Math.max(1, (end - start) * view.pxPerSecond));
  const name = $derived(clipName(clip));
  const tone = $derived(clipTone(lane, clip));
  const filmstrip = $derived(lane.kind === 'video' && clip.kind === 'media' && !!clip.asset);
  const speed = $derived(clip.speed ?? 1);
  const fromSource = $derived(
    clip.in_point + (Math.max(visibleFrom, clip.start) - clip.start) * speed,
  );
  const toSource = $derived(clip.in_point + (Math.min(visibleTo, clip.end) - clip.start) * speed);

  // Keyframe diamonds (SPL-85): one per moment that has a keyframe, dragged along the clip to retime it. The engine
  // keeps keyframes in source seconds, so the drag converts and `onkeyframe` sends one op per property.
  const diamonds = $derived(audio ? [] : diamondsOf(clip));
  let moving = $state<{ at: number; time: number } | null>(null);

  function pressDiamond(event: PointerEvent, at: number, time: number): void {
    if (event.button !== 0 || locked) return;
    event.stopPropagation();
    const target = event.currentTarget as HTMLElement;
    target.setPointerCapture(event.pointerId);
    const startX = event.clientX;
    moving = { at, time };
    const move = (e: PointerEvent) => {
      const next = time + (e.clientX - startX) / view.pxPerSecond;
      moving = { at, time: Math.min(Math.max(next, clip.start), clip.end) };
    };
    const up = () => {
      target.removeEventListener('pointermove', move);
      target.removeEventListener('pointerup', up);
      target.removeEventListener('pointercancel', up);
      const done = moving;
      moving = null;
      if (done && Math.abs(done.time - time) * view.pxPerSecond >= 2) {
        onkeyframe(at, sourceAt(clip, done.time));
      }
    };
    target.addEventListener('pointermove', move);
    target.addEventListener('pointerup', up);
    target.addEventListener('pointercancel', up);
  }
</script>

<div
  class="clip tone-{tone}"
  class:selected
  class:dragging={drag !== null}
  class:locked
  class:audio
  class:filmstrip
  role="option"
  aria-selected={selected}
  aria-label="{name}, {formatLength(clip.duration)}, starts at {formatClock(clip.start)}{locked
    ? ', locked'
    : ''}{clip.link ? ', linked' : ''}"
  tabindex={active ? 0 : -1}
  title={name}
  style:left="{left}px"
  style:width="{width}px"
  style:--clip-color={clip.label_color ?? undefined}
  style:transform={drag && drag.dy ? `translateY(${drag.dy}px)` : undefined}
  data-testid="clip"
  data-clip-id={clip.id}
  data-link={clip.link || undefined}
  data-lane-id={lane.id}
  data-kind={lane.kind}
  data-start={clip.start}
  data-end={clip.end}
  onpointerdown={(event) => onpress(event, 'move')}
  onpointermove={onmove}
  onpointerup={onrelease}
  onpointercancel={oncancel}
  onlostpointercapture={oncancel}
  onkeydown={onkey}
>
  {#if filmstrip}
    <Filmstrip
      clipId={clip.id}
      assetId={clip.asset}
      clipIn={clip.in_point}
      clipOut={clip.out_point}
      pxPerSecond={view.pxPerSecond}
      visibleFrom={fromSource}
      visibleTo={toSource}
      height={lane.height - 8}
    />
  {/if}
  {#if !audio && width >= 36}
    <span class="label">{name}{speed !== 1 ? ` · ${+speed.toFixed(2)}x` : ''}</span>
  {/if}
  {#if locked}
    <span class="lock" aria-hidden="true"><Icon name="lock" size={12} /></span>
  {/if}
  {#if clip.link && !audio}
    <span class="chain" aria-hidden="true" title="Linked: edited together">
      <Icon name="link" size={12} />
    </span>
  {/if}
  {#each diamonds as diamond (diamond.at)}
    {@const time = moving?.at === diamond.at ? moving.time : diamond.time}
    <!-- Dragging is the pointer way; the Keyframes tab edits the same keyframes with the keyboard. -->
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <span
      class="diamond"
      class:moving={moving?.at === diamond.at}
      style:left="{(time - clip.start) * view.pxPerSecond}px"
      title="Keyframe: {diamond.properties.join(', ')}"
      data-testid="keyframe-diamond"
      data-at={diamond.at}
      onpointerdown={(event) => pressDiamond(event, diamond.at, diamond.time)}
    ></span>
  {/each}
  {#if !audio && !locked}
    <span
      class="handle start"
      aria-hidden="true"
      data-testid="trim-start"
      onpointerdown={(event) => {
        event.stopPropagation();
        onpress(event, 'trim-start');
      }}
    ></span>
    <span
      class="handle end"
      aria-hidden="true"
      data-testid="trim-end"
      onpointerdown={(event) => {
        event.stopPropagation();
        onpress(event, 'trim-end');
      }}
    ></span>
  {/if}
</div>

<style>
  .clip {
    --clip-base: var(--clip-color, var(--clip-bg));
    position: absolute;
    top: 4px;
    bottom: 4px;
    display: flex;
    align-items: flex-start;
    min-width: 1px;
    overflow: hidden;
    box-sizing: border-box;
    border: 1px solid color-mix(in srgb, var(--clip-base) 65%, var(--color-text));
    border-radius: var(--radius-md);
    background: var(--clip-base);
    box-shadow: var(--shadow-edge);
    color: var(--color-text);
    font-size: var(--font-size-xs);
    font-weight: var(--font-weight-medium);
    cursor: grab;
    touch-action: none;
    user-select: none;
  }

  .tone-segment {
    --clip-bg: var(--color-clip-segment);
  }
  .tone-song {
    --clip-bg: var(--color-clip-song);
  }
  .tone-overlay {
    --clip-bg: var(--color-clip-overlay);
  }
  .tone-music {
    --clip-bg: var(--color-clip-music);
  }
  .tone-linked {
    --clip-bg: var(--color-clip-linked);
  }
  .tone-text {
    --clip-bg: var(--color-clip-text);
  }

  .audio {
    background: transparent;
    border-color: transparent;
    box-shadow: none;
    cursor: default;
  }

  /* Selection is the tungsten outline and a lit label: the accent means "you are acting on this". */
  .clip.selected {
    outline: 2px solid var(--color-accent);
    outline-offset: -2px;
  }

  .clip.selected .label {
    background: var(--color-accent);
    color: var(--color-accent-text);
  }

  /* Keyboard focus is a ring with a dark gap, so it still shows on a selected clip. */
  .clip:focus-visible {
    outline: var(--focus-ring-width) solid var(--color-focus);
    outline-offset: -2px;
    box-shadow: inset 0 0 0 4px var(--color-bg);
    z-index: 2;
  }

  .dragging {
    z-index: 3;
    opacity: 0.92;
    cursor: grabbing;
    box-shadow: var(--shadow-popover);
  }

  .diamond {
    position: absolute;
    bottom: 3px;
    width: 10px;
    height: 10px;
    margin-left: -5px;
    box-sizing: border-box;
    transform: rotate(45deg);
    border: 1px solid var(--color-readout-bg);
    background: var(--color-accent);
    cursor: ew-resize;
    z-index: 1;
  }

  .diamond.moving {
    background: var(--color-text);
  }

  .locked {
    cursor: not-allowed;
    filter: saturate(0.5);
  }

  .label {
    position: relative;
    min-width: 0;
    max-width: 100%;
    margin: 2px;
    padding: 0 var(--space-2);
    overflow: hidden;
    border-radius: var(--radius-sm);
    line-height: 18px;
    text-overflow: ellipsis;
    white-space: nowrap;
    pointer-events: none;
    z-index: 2;
    transition: background var(--duration-fast);
  }

  /* A label over a filmstrip needs its own backing to stay readable on any frame. */
  .filmstrip .label {
    background: color-mix(in srgb, var(--color-readout-bg) 70%, transparent);
  }

  /* The chain badge: this picture and its sound move and trim together. */
  .chain {
    position: absolute;
    top: var(--space-1);
    right: var(--space-1);
    display: inline-flex;
    padding: 2px;
    border-radius: var(--radius-full);
    background: color-mix(in srgb, var(--color-readout-bg) 70%, transparent);
    pointer-events: none;
  }

  .lock {
    position: absolute;
    right: var(--space-1);
    bottom: var(--space-1);
    display: inline-flex;
    padding: 2px;
    border-radius: var(--radius-full);
    background: color-mix(in srgb, var(--color-readout-bg) 70%, transparent);
    pointer-events: none;
  }

  /* Trim handles: a grip shows on hover and selection, the hit area is wider than the grip. */
  .handle {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 9px;
    cursor: ew-resize;
    z-index: 1;
  }
  .handle.start {
    left: 0;
  }
  .handle.end {
    right: 0;
  }
  .handle::after {
    content: '';
    position: absolute;
    top: 50%;
    left: 3px;
    width: 3px;
    height: 16px;
    margin-top: -8px;
    border-radius: var(--radius-full);
    background: var(--color-text);
    opacity: 0;
    transition: opacity var(--duration-fast);
  }
  .clip:hover .handle::after,
  .clip.selected .handle::after {
    opacity: 0.85;
  }
</style>
