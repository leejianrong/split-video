<script lang="ts">
  import { tick } from 'svelte';
  import type { MenuItem } from './sides';

  // The right-click menu of the timeline's clips (ux-spec #timeline). A plain list of actions that the timeline
  // supplies; it holds no rule. Arrow keys move, Enter picks, Escape or a click outside closes it.
  let { x, y, items, onclose }: { x: number; y: number; items: MenuItem[]; onclose: () => void } =
    $props();

  let menu: HTMLDivElement | undefined = $state();

  $effect(() => {
    void tick().then(() => menu?.querySelector<HTMLElement>('[role="menuitem"]')?.focus());
  });

  function key(event: KeyboardEvent): void {
    const buttons = [...(menu?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])];
    const at = buttons.indexOf(document.activeElement as HTMLElement);
    if (event.key === 'Escape') onclose();
    else if (event.key === 'ArrowDown') buttons[(at + 1) % buttons.length]?.focus();
    else if (event.key === 'ArrowUp') buttons[(at - 1 + buttons.length) % buttons.length]?.focus();
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  function outside(event: PointerEvent): void {
    if (menu && !menu.contains(event.target as Node)) onclose();
  }
</script>

<svelte:window onpointerdowncapture={outside} />

<div
  bind:this={menu}
  class="menu"
  role="menu"
  aria-label="Clip actions"
  tabindex="-1"
  style:left="{x}px"
  style:top="{y}px"
  data-testid="clip-menu"
  onkeydown={key}
>
  {#each items as item (item.id)}
    <button
      type="button"
      role="menuitem"
      data-testid="menu-{item.id}"
      onclick={() => {
        onclose();
        item.run();
      }}
    >
      {item.label}
    </button>
  {/each}
</div>

<style>
  .menu {
    position: fixed;
    z-index: 20;
    display: flex;
    flex-direction: column;
    min-width: 160px;
    padding: var(--space-1);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-md);
    background: var(--color-surface-raised);
    box-shadow: var(--shadow-popover), var(--shadow-edge);
  }

  button {
    padding: var(--space-1) var(--space-3);
    border: 0;
    border-radius: var(--radius-sm);
    background: none;
    color: var(--color-text);
    font: inherit;
    font-size: var(--font-size-sm);
    text-align: left;
    cursor: pointer;
  }

  button:hover,
  button:focus-visible {
    background: var(--color-accent-subtle);
  }

  button:focus-visible {
    outline: var(--focus-ring-width) solid var(--color-focus);
    outline-offset: -2px;
  }
</style>
