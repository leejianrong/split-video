<script lang="ts">
  import Icon from '../ui/icons/Icon.svelte';
  import type { Lane } from './lanes';

  // The header of a lane: its name and the toggles of ux-spec #timeline. Lock on every lane, hide on video lanes, mute
  // on audio lanes. A toggle changes the track's flag through the engine (`set_track_flags`), so what the header shows
  // is always what is saved. State is shown by an icon and the pressed state, never by colour alone.
  let { lane, ontoggle }: { lane: Lane; ontoggle: (flag: 'locked' | 'hidden' | 'muted') => void } =
    $props();

  const track = $derived(lane.track);
</script>

<div
  class="head"
  class:locked={track.locked}
  class:linked={lane.linked}
  style:height="{lane.height}px"
  data-testid="lane-header"
  data-lane-id={lane.id}
  data-kind={lane.kind}
>
  <span class="name">
    {#if lane.linked}<span class="chain" title="Sound detached from a picture; linked to it">
        <Icon name="link" size={12} />
      </span>{/if}{lane.name}
  </span>
  <span class="toggles">
    <button
      type="button"
      aria-pressed={track.locked}
      aria-label="Lock {lane.name}"
      title={track.locked ? `Unlock ${lane.name}` : `Lock ${lane.name}`}
      data-testid="toggle-lock"
      onclick={() => ontoggle('locked')}
    >
      <Icon name={track.locked ? 'lock' : 'unlock'} size={14} />
    </button>
    {#if lane.canHide}
      <button
        type="button"
        aria-pressed={track.hidden}
        aria-label="Hide {lane.name}"
        title={track.hidden ? `Show ${lane.name}` : `Hide ${lane.name}`}
        data-testid="toggle-hide"
        onclick={() => ontoggle('hidden')}
      >
        <Icon name={track.hidden ? 'eyeOff' : 'eye'} size={14} />
      </button>
    {/if}
    {#if lane.canMute}
      <button
        type="button"
        aria-pressed={track.muted}
        aria-label="Mute {lane.name}"
        title={track.muted ? `Unmute ${lane.name}` : `Mute ${lane.name}`}
        data-testid="toggle-mute"
        onclick={() => ontoggle('muted')}
      >
        <Icon name={track.muted ? 'volumeOff' : 'volume'} size={14} />
      </button>
    {/if}
  </span>
</div>

<style>
  /* The kind strip on the left edge repeats the clip colour of the lane, so a header and its clips pair up. */
  .head {
    --kind: var(--color-clip-segment);
    position: relative;
    display: flex;
    flex-direction: column;
    justify-content: center;
    gap: var(--space-1);
    box-sizing: border-box;
    padding: 0 var(--space-2) 0 var(--space-3);
    border-bottom: 1px solid var(--color-border);
    background: var(--color-surface);
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
    font-weight: var(--font-weight-medium);
  }

  .head::before {
    content: '';
    position: absolute;
    top: 6px;
    bottom: 6px;
    left: 0;
    width: 3px;
    border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
    background: var(--kind);
  }

  .head[data-kind='overlay'] {
    --kind: var(--color-clip-overlay);
  }
  .head[data-kind='text'] {
    --kind: var(--color-clip-text);
  }
  .head[data-kind='main-audio'] {
    --kind: var(--color-waveform);
  }
  .head[data-kind='music'] {
    --kind: var(--color-clip-music);
  }
  .head.linked {
    --kind: var(--color-clip-linked);
  }

  .name {
    display: flex;
    align-items: center;
    gap: var(--space-1);
    overflow: hidden;
    color: var(--color-text);
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .chain {
    display: inline-flex;
    flex: none;
    color: var(--color-text-muted);
  }

  .toggles {
    display: flex;
    gap: var(--space-0);
  }

  button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 20px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: var(--radius-sm);
    background: transparent;
    color: var(--color-text-muted);
    cursor: pointer;
    transition:
      background var(--duration-fast),
      color var(--duration-fast);
  }

  button:hover {
    background: var(--color-surface-hover);
    color: var(--color-text);
  }

  /* On: the control is doing something to the lane, so it takes the accent. */
  button[aria-pressed='true'] {
    border-color: var(--color-accent);
    background: var(--color-accent-subtle);
    color: var(--color-accent);
  }

  button:focus-visible {
    outline: var(--focus-ring-width) solid var(--color-focus);
    outline-offset: 1px;
  }
</style>
