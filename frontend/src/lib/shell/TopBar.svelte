<script lang="ts">
  import { CANVASES, type CanvasId } from '../state/canvas';
  import { formatLength } from '../format';
  import { hrefTo } from '../state/route';
  import { exports } from '../state/exports.svelte';
  import { project } from '../state/project.svelte';
  import { ui } from '../state/ui.svelte';
  import Button from '../ui/Button.svelte';
  import Icon from '../ui/icons/Icon.svelte';
  import IconButton from '../ui/IconButton.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import ServerStatus from './ServerStatus.svelte';
  import ShareDialog from '../share/ShareDialog.svelte';
  import { session } from '../state/session.svelte';

  // The top bar (docs/ux-spec.md#layout): logo, project name and length, save state, canvas ratio, server status,
  // help and Export. Everything it shows comes from the project store; nothing here edits.
  const saved = $derived(project.project?.resumed ? 'Saved' : 'No changes yet');
  let shareOpen = $state(false);
</script>

<header class="bar" data-region="top-bar">
  <a class="logo" href={hrefTo({ view: 'start' })}>
    <span class="mark" aria-hidden="true"></span>split-video
  </a>
  <a class="library" href={hrefTo({ view: 'library', dir: '' })}>
    <Icon name="folder" size={16} /> Library
  </a>

  {#if project.project}
    <span class="slash" aria-hidden="true">/</span>
    <span class="name" data-testid="project-name">{project.project.filename}</span>
    <span class="muted" data-testid="project-length">{formatLength(project.project.duration)}</span>
    <span
      class="muted saved"
      data-testid="saved-state"
      title={`Project revision ${project.revision}`}
    >
      <Icon name="check" size={14} />
      {saved}
    </span>
  {/if}

  <div class="right">
    <select
      class="ratio"
      aria-label="Canvas ratio"
      data-testid="ratio"
      value={project.canvas}
      disabled={!project.timeline}
      onchange={async (e) => {
        const select = e.currentTarget;
        await project.setCanvas(select.value as CanvasId);
        select.value = project.canvas; // a refused edit leaves the stored canvas showing
      }}
    >
      {#each CANVASES as c (c.id)}
        <option value={c.id}>{c.id}</option>
      {/each}
    </select>
    <InfoTip label="About the canvas ratio">The output shape. The preview follows it.</InfoTip>
    <ServerStatus />
    <IconButton
      label="Keyboard shortcuts"
      icon="help"
      action="help.toggle"
      onclick={() => (ui.helpOpen = true)}
    />
    {#if session.hosted}
      <Button onclick={() => (shareOpen = true)} data-testid="share-button">Share</Button>
    {/if}
    <Button
      variant="primary"
      onclick={() => (ui.exportOpen = true)}
      aria-label={exports.active.length
        ? `Export and render queue, ${exports.active.length} rendering`
        : 'Export'}
      data-testid="export-button"
    >
      Export
      {#if exports.active.length}
        <span class="badge" data-testid="queue-badge">{exports.active.length}</span>
      {/if}
    </Button>
  </div>
</header>

{#if session.hosted}
  <ShareDialog bind:open={shareOpen} />
{/if}

<style>
  .bar {
    display: flex;
    align-items: center;
    gap: var(--space-4);
    min-width: 0;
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
  }

  /* A playhead with a cut in it: the one mark of the product */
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

  .slash {
    color: var(--color-border-strong);
  }

  .library {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    color: var(--color-text-muted);
    text-decoration: none;
  }
  .library:hover {
    color: var(--color-text);
  }

  .name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-weight: var(--font-weight-medium);
  }

  .muted {
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
    white-space: nowrap;
  }
  [data-testid='project-length'] {
    font-family: var(--font-mono);
  }

  .saved {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
  }

  .badge {
    min-width: 18px;
    margin-left: var(--space-1);
    padding: 0 5px;
    border-radius: var(--radius-full);
    background: var(--color-accent-text);
    color: var(--color-accent-hover);
    font-size: var(--font-size-sm);
    font-variant-numeric: tabular-nums;
    text-align: center;
  }

  .ratio {
    height: var(--control-height-sm, 28px);
    padding: 0 var(--space-2);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-md);
    background: var(--color-bg);
    box-shadow: var(--shadow-recess);
    color: var(--color-text);
    font-family: var(--font-mono);
    font-size: var(--font-size-sm);
    cursor: pointer;
  }

  .right {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    margin-left: auto;
    flex: none;
  }
</style>
