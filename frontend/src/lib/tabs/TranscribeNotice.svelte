<script lang="ts">
  import { assets } from '../state/assets.svelte';
  import { project } from '../state/project.svelte';
  import { quickActions } from '../state/quickActions.svelte';
  import { selection } from '../state/selection.svelte';
  import Button from '../ui/Button.svelte';
  import ProgressBar from '../ui/ProgressBar.svelte';

  // The empty state of a panel that is made from the transcript: what is missing, and Transcribe (or its progress).
  // The transcript itself is read by the tab that shows this.
  let { message }: { message: string } = $props();

  const target = $derived(assets.byId(selection.assetId) ?? assets.byPath(project.id));
  const run = $derived(target ? quickActions.view(target.id, 'transcribe') : null);
  const running = $derived(
    run !== null &&
      (run.state === 'running' || run.state === 'queued' || run.state === 'submitting'),
  );
</script>

<div class="notice" data-testid="transcribe-notice">
  <p class="lead">{message}</p>
  {#if running && run}
    <div role="status" data-testid="transcribe-running">
      <ProgressBar value={run.fraction} label="Transcribing" />
      <Button size="sm" onclick={() => target && quickActions.cancel(target.id, 'transcribe')}>
        Cancel
      </Button>
    </div>
  {:else}
    {#if run?.state === 'error' && run.error}
      <p class="error" role="alert">{run.error.message}</p>
    {/if}
    <Button
      size="sm"
      data-testid="transcribe"
      disabled={!target || !target.present || !target.has_audio}
      onclick={() => target && quickActions.run('transcribe', target)}
    >
      Transcribe
    </Button>
  {/if}
</div>

<style>
  .notice {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px dashed var(--color-border-strong);
    border-radius: var(--radius-md);
  }

  p {
    margin: 0;
  }

  .lead {
    font-size: var(--font-size-sm);
  }

  .error {
    color: var(--color-danger);
    font-size: var(--font-size-xs);
  }
</style>
