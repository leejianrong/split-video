<script lang="ts">
  import { untrack } from 'svelte';
  import { announce } from '../a11y/announce';
  import { classification } from '../state/classification.svelte';
  import { project } from '../state/project.svelte';
  import Button from '../ui/Button.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import ProgressBar from '../ui/ProgressBar.svelte';
  import Slider from '../ui/Slider.svelte';
  import { BUCKETS } from './bands';

  // The audio-class controls of the timeline toolbar: Analyze audio (the existing analysis job, with progress and a
  // real Cancel), then a legend of the colours and a threshold panel. A threshold change asks the server to derive
  // the bands again from the stored scores; the model does not run again.
  $effect(() => {
    const id = project.id;
    untrack(() => {
      classification.reset();
      if (id && project.status === 'ready') void classification.load(id);
    });
  });

  let open = $state(false);
  let draft = $state<Record<string, number>>({});
  let timer: ReturnType<typeof setTimeout> | undefined;
  const busy = $derived(classification.state === 'starting' || classification.state === 'running');

  $effect(() => {
    if (open) draft = { ...classification.thresholds };
  });

  function change(id: string, value: number) {
    draft = { ...draft, [id]: value };
    clearTimeout(timer);
    timer = setTimeout(() => {
      void classification.setThresholds(draft).then(() => announce('Audio classes updated'));
    }, 250);
  }
  $effect(() => () => clearTimeout(timer));
</script>

{#if project.id}
  {#if busy}
    <span class="running" role="status" data-testid="analyze-running">
      <span>Analyzing audio</span>
      <span class="bar">
        <ProgressBar value={classification.fraction} label="Analyzing audio" />
      </span>
      <Button size="sm" data-testid="analyze-cancel" onclick={() => classification.cancel()}>
        Cancel
      </Button>
    </span>
  {:else if !classification.analyzed}
    <Button
      size="sm"
      data-testid="analyze-audio"
      title="Colour the audio lane by what is heard: music, singing, speech, applause, laughter"
      onclick={() => classification.analyze()}
    >
      Analyze audio
    </Button>
  {/if}
  {#if classification.state === 'error' && classification.error}
    <span class="error" role="alert" data-testid="analyze-error">
      {classification.error.message}
    </span>
  {/if}
  {#if classification.analyzed}
    <ul class="legend" aria-label="Audio classes" data-testid="class-legend">
      {#each BUCKETS as bucket (bucket.id)}
        <li>
          <span class="swatch" style:background="var(--color-class-{bucket.id})"></span>
          {bucket.label}
        </li>
      {/each}
    </ul>
    <Button
      size="sm"
      variant="ghost"
      aria-expanded={open}
      aria-controls="class-thresholds"
      data-testid="class-thresholds-toggle"
      onclick={() => (open = !open)}
    >
      Sensitivity
    </Button>
    {#if open}
      <div class="panel" id="class-thresholds" role="group" aria-label="Class sensitivity">
        <div class="panel-head">
          Sensitivity
          <InfoTip label="About sensitivity">
            Lower finds more, higher is stricter. The recording is not analysed again.
          </InfoTip>
        </div>
        {#each BUCKETS as bucket (bucket.id)}
          <Slider
            label={bucket.label}
            min={0.05}
            max={0.95}
            step={0.05}
            format={(v) => v.toFixed(2)}
            value={draft[bucket.id] ?? classification.thresholds[bucket.id] ?? 0.3}
            oninput={(event) => change(bucket.id, Number(event.currentTarget.value))}
            data-testid="threshold-{bucket.id}"
          />
        {/each}
      </div>
    {/if}
  {/if}
{/if}

<style>
  .running {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
    font-size: var(--font-size-xs);
    color: var(--color-text-muted);
  }

  .bar {
    width: 120px;
  }

  .error {
    color: var(--color-danger);
    font-size: var(--font-size-xs);
  }

  .legend {
    display: flex;
    flex-wrap: nowrap;
    gap: var(--space-3);
    margin: 0 var(--space-2);
    padding: 0;
    list-style: none;
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
    white-space: nowrap;
  }

  .legend li {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
  }

  @media (max-width: 1100px) {
    .legend {
      display: none;
    }
  }

  .swatch {
    width: 10px;
    height: 4px;
    border-radius: var(--radius-full);
  }

  .panel {
    position: absolute;
    top: var(--size-toolbar-height);
    right: var(--space-3);
    z-index: 20;
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    width: 280px;
    padding: var(--space-3);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-lg);
    background: var(--color-surface-raised);
    box-shadow: var(--shadow-popover);
  }

  .panel-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-weight: var(--font-weight-medium);
  }
</style>
