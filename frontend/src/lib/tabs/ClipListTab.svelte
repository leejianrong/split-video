<script lang="ts">
  import { announce } from '../a11y/announce';
  import { formatClock } from '../format';
  import { clipSelection } from '../state/clipSelection.svelte';
  import { reportEditError } from '../state/editErrors';
  import { playhead } from '../state/playhead.svelte';
  import { project } from '../state/project.svelte';
  import { ui } from '../state/ui.svelte';
  import { titleOps } from '../timeline/edits';
  import { clipName } from '../timeline/lanes';
  import Button from '../ui/Button.svelte';
  import { EMPTY_COPY } from '../shell/tabs';

  // The Text and Audio tabs: the clips of that kind already on the timeline (click one to select it and move the playhead
  // there), or, with none, the empty state (ux-spec #empty-states) with the next step.
  let { kind }: { kind: 'text' | 'audio' } = $props();

  const tracks = $derived(project.timeline?.tracks ?? []);
  const clips = $derived(
    tracks
      .filter((t) => (kind === 'text' ? t.kind === 'video' && !t.magnetic : t.kind === 'audio'))
      .flatMap((t) => t.clips)
      .filter((c) => (kind === 'text' ? c.kind === 'text' : true))
      .sort((a, b) => a.start - b.start),
  );

  function go(id: string, start: number) {
    clipSelection.select(id);
    playhead.seek(start);
    announce(
      `Selected ${clips.find((c) => c.id === id)?.label || 'clip'} at ${formatClock(start)}`,
    );
  }

  async function addTitle() {
    const { ops, id } = titleOps(tracks, playhead.time);
    if (await project.applyOps(ops)) {
      clipSelection.select(id);
      announce('Title added. Change its words in the inspector');
    } else reportEditError();
  }
</script>

<section class="tab" aria-label={kind === 'text' ? 'Text' : 'Audio'} data-testid="{kind}-tab">
  <h2>{kind === 'text' ? 'Text' : 'Audio'}</h2>
  {#if clips.length === 0}
    <div class="empty" data-testid="panel-empty">
      <p class="lead">{EMPTY_COPY[kind]}</p>
      {#if kind === 'text'}
        <p class="muted">
          A title shows words over the picture. Add one at the playhead, then change its words in
          the inspector.
        </p>
        <Button size="sm" variant="primary" data-testid="add-title" onclick={addTitle}>
          Add a title
        </Button>
      {:else}
        <p class="muted">
          Drag an audio file from Media onto the timeline. It gets its own Music lane.
        </p>
        <Button size="sm" data-testid="open-media" onclick={() => (ui.activeTab = 'media')}>
          Open Media
        </Button>
      {/if}
    </div>
  {:else}
    {#if kind === 'text'}
      <Button size="sm" variant="secondary" data-testid="add-title" onclick={addTitle}>
        Add a title
      </Button>
    {/if}
    <ul aria-label={kind === 'text' ? 'Titles' : 'Audio clips'}>
      {#each clips as clip (clip.id)}
        <li>
          <button type="button" data-testid="clip-row" onclick={() => go(clip.id, clip.start)}>
            <span class="name">{clipName(clip)}</span>
            <span class="muted">{formatClock(clip.start)}</span>
          </button>
        </li>
      {/each}
    </ul>
  {/if}
</section>

<style>
  .tab {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-4);
  }

  h2 {
    margin: 0;
    font-size: var(--font-size-base);
    font-weight: var(--font-weight-bold);
  }

  p {
    margin: 0;
  }

  .empty {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-5) 0;
    text-align: center;
  }

  .muted {
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
  }

  ul {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    margin: 0;
    padding: 0;
    list-style: none;
  }

  li button {
    display: flex;
    justify-content: space-between;
    gap: var(--space-2);
    width: 100%;
    padding: var(--space-2);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    background: var(--color-surface);
    color: var(--color-text);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  li button:hover {
    background: var(--color-surface-raised);
  }

  .name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
</style>
