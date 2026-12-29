<script lang="ts">
  import type { Upload } from '../state/assets.svelte';
  import { assets } from '../state/assets.svelte';
  import Button from '../ui/Button.svelte';
  import ProgressBar from '../ui/ProgressBar.svelte';
  import { formatBytes, speedLine, stageFraction, stageLabel } from './format';

  // The progress of a hosted upload: the stage and percent, the bar, then speed and time left in the data face, and
  // Pause / Resume. Stages: checking the file (hashing), uploading parts, finishing (the server joins and checks them).
  let { upload }: { upload: Upload } = $props();

  const p = $derived(upload.progress);
  const fraction = $derived(p ? stageFraction(p) : null);
  const paused = $derived(p?.phase === 'paused');
  const canPause = $derived(p?.phase === 'uploading');
</script>

{#if p}
  <span class="stage" data-testid="upload-stage" data-phase={p.phase}>
    {stageLabel(p)}{fraction === null ? '' : ` ${Math.round(fraction * 100)}%`}
  </span>
  <ProgressBar value={fraction} label={`${stageLabel(p)} ${upload.name}`} />
  <span class="meta" data-testid="upload-meta">
    {#if p.phase === 'uploading' || p.phase === 'paused'}
      {formatBytes(p.loaded)} of {formatBytes(p.total)}{speedLine(p) ? ` · ${speedLine(p)}` : ''}
    {:else}
      {formatBytes(p.total)}
    {/if}
  </span>
  {#if canPause || paused}
    <span class="actions">
      {#if paused}
        <Button
          size="sm"
          data-testid="upload-resume"
          onclick={() => assets.resumeUpload(upload.id)}
        >
          Resume
        </Button>
      {:else}
        <Button
          size="sm"
          variant="secondary"
          data-testid="upload-pause"
          onclick={() => assets.pauseUpload(upload.id)}
        >
          Pause
        </Button>
      {/if}
    </span>
  {/if}
{/if}

<style>
  .meta {
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
  }
  .actions {
    display: flex;
    gap: var(--space-1);
  }
</style>
