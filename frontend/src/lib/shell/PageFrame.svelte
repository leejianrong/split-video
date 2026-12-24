<script lang="ts">
  import type { Snippet } from 'svelte';
  import { hrefTo } from '../state/route';
  import ServerStatus from './ServerStatus.svelte';

  // The frame of the pages that are not the editor (start, library, project errors): a top bar and a main region.
  let { title, note, children }: { title: string; note?: string; children: Snippet } = $props();
</script>

<div class="page">
  <header class="bar">
    <a class="logo" href={hrefTo({ view: 'start' })}>
      <span class="mark" aria-hidden="true"></span>split-video
    </a>
    <span class="title">{title}</span>
    {#if note}<span class="note">{note}</span>{/if}
    <ServerStatus />
  </header>
  <main class="main">{@render children()}</main>
</div>

<style>
  .page {
    display: flex;
    flex-direction: column;
    min-height: 100vh;
  }

  .bar {
    display: flex;
    align-items: center;
    gap: var(--space-4);
    height: var(--size-topbar-height);
    padding: 0 var(--space-4);
    border-bottom: 1px solid var(--color-border);
    background: var(--color-surface);
  }

  .logo {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
    color: var(--color-text);
    font-weight: var(--font-weight-bold);
    font-size: var(--font-size-md);
    letter-spacing: var(--letter-spacing-heading);
    text-decoration: none;
    white-space: nowrap;
  }

  .mark {
    width: 6px;
    height: 18px;
    border-radius: var(--radius-sm);
    background: linear-gradient(
      to bottom,
      var(--color-accent) 0 42%,
      transparent 42% 58%,
      var(--color-accent) 58%
    );
  }

  .title,
  .note {
    color: var(--color-text-muted);
  }

  .title,
  .note {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .main {
    flex: 1;
    min-width: 0;
    padding: var(--space-6) var(--space-7);
  }

  /* Small windows (down to a phone): tighter bar and padding, the reassurance note makes room. */
  @media (max-width: 900px) {
    .main {
      padding: var(--space-5) var(--space-4);
    }
  }
  @media (max-width: 640px) {
    .bar {
      gap: var(--space-3);
    }
    .note {
      display: none;
    }
  }
</style>
