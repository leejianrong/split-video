<script lang="ts">
  import type { TabId } from '../state/layout';
  import CaptionsTab from '../tabs/captions/CaptionsTab.svelte';
  import HighlightsTab from '../tabs/highlights/HighlightsTab.svelte';
  import MediaTab from '../tabs/media/MediaTab.svelte';
  import TranscriptTab from '../tabs/transcript/TranscriptTab.svelte';
  import { clipSelection } from '../state/clipSelection.svelte';
  import { project } from '../state/project.svelte';
  import ClipListTab from '../tabs/ClipListTab.svelte';
  import Button from '../ui/Button.svelte';
  import { EMPTY_COPY, TABS } from './tabs';

  // The content of one left tab. Media (SPL-63), Highlights (SPL-64) and Transcript (SPL-86) are built; the other tabs say what their empty state says
  // (ux-spec #empty-states) until their cards land.
  let { tab }: { tab: TabId } = $props();
  const firstClip = $derived(
    project.timeline?.tracks.find((t) => t.kind === 'video')?.clips[0]?.id,
  );
  const title = $derived(TABS.find((t) => t.id === tab)?.label ?? '');
</script>

{#if tab === 'media'}
  <MediaTab />
{:else if tab === 'highlights'}
  <HighlightsTab />
{:else if tab === 'captions'}
  <CaptionsTab />
{:else if tab === 'transcript'}
  <TranscriptTab />
{:else if tab === 'text' || tab === 'audio'}
  <ClipListTab kind={tab} />
{:else}
  <section class="panel-content" aria-label={title}>
    <h2>{title}</h2>
    <div class="empty" data-testid="panel-empty">
      <p>{EMPTY_COPY[tab]}</p>
      <p class="hint">
        Colour, fades, speed and crop already live in the inspector: select a clip to change them.
      </p>
      <Button
        size="sm"
        data-testid="show-clip-settings"
        disabled={!firstClip}
        onclick={() => firstClip && clipSelection.select(firstClip)}
      >
        Select the first clip
      </Button>
    </div>
  </section>
{/if}

<style>
  .panel-content {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-4);
  }

  h2 {
    font-size: var(--font-size-base);
    font-weight: var(--font-weight-bold);
  }

  .empty {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-5) 0;
    color: var(--color-text-muted);
    text-align: center;
  }

  p {
    margin: 0;
  }

  .hint {
    font-size: var(--font-size-xs);
  }
</style>
