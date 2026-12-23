<script lang="ts">
  import type { Snippet } from 'svelte';
  import Icon from './icons/Icon.svelte';

  // The (i) button: explanation lives one interaction away from the surface (docs/DESIGN.md). A real button with an
  // accessible name; the popover opens on hover, keyboard focus and click, and closes on Escape or blur.
  let { label, children }: { label: string; children: Snippet } = $props();
  const uid = $props.id();
  let open = $state(false);
  let pinned = $state(false);
  const shown = $derived(open || pinned);
</script>

<span
  class="info"
  role="presentation"
  onmouseenter={() => (open = true)}
  onmouseleave={() => (open = false)}
>
  <button
    type="button"
    class="trigger"
    aria-label={label}
    aria-describedby={shown ? `info-${uid}` : undefined}
    aria-expanded={shown}
    onfocus={() => (open = true)}
    onblur={() => ((open = false), (pinned = false))}
    onclick={() => (pinned = !pinned)}
    onkeydown={(e) => {
      if (e.key === 'Escape' && shown) {
        e.stopPropagation();
        open = pinned = false;
      }
    }}
  >
    <Icon name="info" size={14} />
  </button>
  {#if shown}
    <span class="popover" role="tooltip" id="info-{uid}">{@render children()}</span>
  {/if}
</span>

<style>
  .info {
    position: relative;
    display: inline-flex;
  }
  .trigger {
    display: inline-grid;
    place-items: center;
    width: 20px;
    height: 20px;
    padding: 0;
    border: 0;
    border-radius: var(--radius-full);
    background: transparent;
    color: var(--color-text-muted);
    cursor: pointer;
  }
  .trigger:hover,
  .trigger[aria-expanded='true'] {
    color: var(--color-text);
    background: var(--color-surface-hover);
  }
  .popover {
    position: absolute;
    top: calc(100% + var(--space-1));
    right: 0;
    z-index: var(--z-tooltip);
    width: max-content;
    max-width: 260px;
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-md);
    background: var(--color-surface-raised);
    box-shadow: var(--shadow-popover);
    color: var(--color-text);
    font-size: var(--font-size-sm);
    font-weight: var(--font-weight-normal);
    line-height: var(--line-height-base);
  }
</style>
