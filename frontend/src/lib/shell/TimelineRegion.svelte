<script lang="ts">
  import { announce } from '../a11y/announce';
  import { registerAction } from '../a11y/dispatcher';
  import { clipSelection } from '../state/clipSelection.svelte';
  import { reportEditError } from '../state/editErrors';
  import { playhead } from '../state/playhead.svelte';
  import { project } from '../state/project.svelte';
  import { snapping } from '../state/snapping.svelte';
  import { toasts } from '../state/toasts.svelte';
  import { timelineView } from '../state/timelineView.svelte';
  import { deleteSelection } from '../timeline/actions';
  import { splitOps, splitTargets } from '../timeline/edits';
  import { aloneOps } from '../timeline/sides';
  import { buildLanes } from '../timeline/lanes';
  import { sliderToZoom, zoomToSlider } from '../timeline/scale';
  import ClassControl from '../timeline/ClassControl.svelte';
  import Timeline from '../timeline/Timeline.svelte';
  import IconButton from '../ui/IconButton.svelte';
  import Slider from '../ui/Slider.svelte';

  // The timeline region: the toolbar (ux-spec #timeline) and the timeline itself (lib/timeline).
  const zoomValue = $derived(
    zoomToSlider(timelineView.pxPerSecond, timelineView.duration, timelineView.width),
  );

  /** Cut the selected clips (or, with none selected, the topmost one) at the playhead: one edit, then select the right halves. */
  async function splitAtPlayhead(): Promise<void> {
    const time = playhead.time;
    const targets = splitTargets(buildLanes(project.timeline), time, clipSelection.ids);
    if (targets.length === 0) {
      toasts.show({
        kind: 'warning',
        message: clipSelection.ids.length
          ? 'The playhead is not inside a selected clip, so nothing was split.'
          : 'The playhead is not on a clip. Move it onto one, then split.',
      });
      return;
    }
    const split = splitOps(targets, time);
    if (!(await project.applyOps(clipSelection.linked ? split : aloneOps(split)))) {
      reportEditError();
      return;
    }
    const clips = buildLanes(project.timeline).flatMap((l) => l.clips);
    const right = targets.flatMap((cut) => {
      const left = clips.find((c) => c.id === cut.id);
      return clips.filter(
        (c) =>
          c.id !== cut.id &&
          c.in_point === left?.out_point &&
          Math.abs(c.start - (left?.end ?? NaN)) < 1e-6,
      );
    });
    clipSelection.ids = right.map((c) => c.id);
    announce(`Split at ${time.toFixed(1)} seconds`);
  }

  /** Undo or redo; what the engine's history says the step reverts is announced. */
  async function step(direction: 'undo' | 'redo'): Promise<void> {
    const label = direction === 'undo' ? project.history?.undo_label : project.history?.redo_label;
    if (!(direction === 'undo' ? project.history?.can_undo : project.history?.can_redo)) return;
    if (!(await project.step(direction))) {
      reportEditError();
      return;
    }
    announce(`${direction === 'undo' ? 'Undid' : 'Redid'} ${label ?? 'the last edit'}`);
  }
  $effect(() => registerAction('history.undo', () => void step('undo')));
  $effect(() => registerAction('history.redo', () => void step('redo')));
  $effect(() => registerAction('timeline.split', () => void splitAtPlayhead()));
  $effect(() => registerAction('timeline.splitAlias', () => void splitAtPlayhead()));
</script>

<section class="timeline" data-region="timeline" aria-label="Timeline">
  <div class="toolbar" role="toolbar" aria-label="Timeline tools">
    <IconButton
      label="Undo"
      icon="undo"
      action="history.undo"
      size="sm"
      disabled={!project.history?.can_undo}
      onclick={() => step('undo')}
    />
    <IconButton
      label="Redo"
      icon="redo"
      action="history.redo"
      size="sm"
      disabled={!project.history?.can_redo}
      onclick={() => step('redo')}
    />
    <IconButton
      label="Split at the playhead"
      icon="scissors"
      action="timeline.split"
      size="sm"
      disabled={!project.timeline?.tracks.some((t) => t.clips.length)}
      onclick={splitAtPlayhead}
    />
    <IconButton
      label="Delete"
      icon="trash"
      action="timeline.delete"
      size="sm"
      disabled={clipSelection.ids.length === 0}
      data-testid="delete-tool"
      onclick={() => deleteSelection()}
    />
    <IconButton
      label="Linked selection"
      icon="link"
      size="sm"
      aria-pressed={clipSelection.linked}
      data-testid="linked-toggle"
      onclick={() =>
        announce(clipSelection.toggleLinked() ? 'Linked selection on' : 'Linked selection off')}
    />
    <IconButton
      label="Snapping"
      icon="magnet"
      action="timeline.snapping"
      size="sm"
      aria-pressed={snapping.enabled}
      data-testid="snapping-toggle"
      onclick={() => announce(snapping.toggle() ? 'Snapping on' : 'Snapping off')}
    />
    <span class="status" data-testid="snapping-status">
      {snapping.enabled ? 'Snapping on' : 'Snapping off'}
    </span>
    <ClassControl />
    <span class="spacer"></span>
    <IconButton
      label="Zoom out"
      icon="minus"
      action="timeline.zoom"
      size="sm"
      onclick={() => timelineView.zoomBy(1 / 1.4)}
    />
    <div class="zoom">
      <Slider
        label="Zoom"
        inline
        min={0}
        max={100}
        step={1}
        format={(v) => `${Math.round(v)}%`}
        bind:value={
          () => zoomValue,
          (v) => timelineView.zoomTo(sliderToZoom(v, timelineView.duration, timelineView.width))
        }
        data-testid="zoom-slider"
      />
    </div>
    <IconButton
      label="Zoom in"
      icon="plus"
      action="timeline.zoom"
      size="sm"
      onclick={() => timelineView.zoomBy(1.4)}
    />
    <IconButton
      label="Fit the whole timeline"
      icon="fit"
      action="timeline.fit"
      size="sm"
      onclick={() => timelineView.fit()}
    />
  </div>
  <Timeline />
</section>

<style>
  .timeline {
    display: flex;
    flex-direction: column;
    position: relative;
    min-width: 0;
    min-height: 0;
    border-top: 1px solid var(--color-border);
    background: var(--color-surface);
  }

  .toolbar {
    display: flex;
    flex: none;
    align-items: center;
    gap: var(--space-1);
    height: var(--size-toolbar-height);
    padding: 0 var(--space-3);
    border-bottom: 1px solid var(--color-border);
    background: var(--color-surface-raised);
    box-shadow: var(--shadow-edge);
  }

  .status {
    margin: 0 var(--space-2) 0 var(--space-1);
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
    white-space: nowrap;
  }

  .spacer {
    flex: 1;
  }

  .zoom {
    flex: 0 1 200px;
    min-width: 72px;
  }

  /* A narrow window drops the words (the pressed buttons carry the state) before it clips a tool. */
  @media (max-width: 1100px) {
    .status {
      display: none;
    }
  }
</style>
