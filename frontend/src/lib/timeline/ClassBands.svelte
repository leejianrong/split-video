<script lang="ts">
  import { assets } from '../state/assets.svelte';
  import { classification } from '../state/classification.svelte';
  import { project } from '../state/project.svelte';
  import { bandsOnTimeline } from './bands';
  import type { Lane } from './lanes';
  import { timeToX, visibleRange, type View } from './scale';

  // The audio classes as a strip along the bottom of the audio lane, under the waveform: one box per region, placed
  // with the same time-to-pixel mapping as the clips and the waveform, so the three always agree. Only the regions
  // on screen are elements.
  let { lane, view, width, height }: { lane: Lane; view: View; width: number; height: number } =
    $props();

  const asset = $derived(assets.byPath(project.id));
  const bands = $derived.by(() => {
    if (!asset || !classification.analyzed) return [];
    const range = visibleRange(view, width);
    return bandsOnTimeline(classification.regions, lane.clips, asset.id, range.start, range.end);
  });
</script>

{#if bands.length > 0}
  <div class="bands" style:height="{height}px" data-testid="class-bands" aria-hidden="true">
    {#each bands as band, i (i)}
      {@const x = timeToX(band.start, view)}
      <span
        class="band"
        style:left="{x}px"
        style:width="{Math.max(1, timeToX(band.end, view) - x)}px"
        style:background="var(--color-class-{band.bucket})"
        data-testid="class-band"
        data-bucket={band.bucket}
        data-start={band.start}
        data-end={band.end}
      ></span>
    {/each}
  </div>
{/if}

<style>
  .bands {
    position: absolute;
    right: 0;
    bottom: 0;
    left: 0;
    overflow: hidden;
    pointer-events: none;
  }

  .band {
    position: absolute;
    top: 1px;
    bottom: 0;
    opacity: 0.9;
  }
</style>
