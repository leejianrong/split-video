<script lang="ts">
  import type { ClipOut, TrackOut } from '../api/client';
  import { announce } from '../a11y/announce';
  import { playhead } from '../state/playhead.svelte';
  import { project } from '../state/project.svelte';
  import { reportEditError } from '../state/editErrors';
  import Button from '../ui/Button.svelte';
  import IconButton from '../ui/IconButton.svelte';
  import Select from '../ui/Select.svelte';
  import NumberField from './NumberField.svelte';
  import {
    MAX_KEYFRAMES,
    animatable,
    keyframeOp,
    keyframesOf,
    removeAt,
    retime,
    staticValue,
    toSource,
    toTimeline,
    upsert,
    valueAt,
    type Keyframe,
    type KeyframeProperty,
  } from './keyframes';

  // Keyframes of the selected clip (SPL-85): pick a property, add a keyframe at the playhead, edit its time and value,
  // remove it. Every change is one `set_keyframes` op (the whole list of that property) through `project.applyOps`;
  // the engine checks the rules. The same keyframes show as diamonds on the clip in the timeline, where they can be
  // dragged in time. Easing curves and Bezier handles are not offered: the engine interpolates linearly.
  let { clip, track, locked }: { clip: ClipOut; track: TrackOut; locked: boolean } = $props();

  const specs = $derived(animatable(clip, track.kind));
  let chosen = $state<KeyframeProperty>('x');
  const property = $derived(specs.find((s) => s.id === chosen) ?? specs[0]);
  const list = $derived(property ? keyframesOf(clip, property.id) : []);
  const fallback = $derived(property ? staticValue(clip, property.id) : 0);
  const at = $derived(toSource(clip, playhead.time));
  const onClip = $derived(playhead.time >= clip.start && playhead.time <= clip.end);
  const here = $derived(list.some((k) => Math.abs(k.at - at) < 0.005));
  const percent = (v: number): number => v * 100;
  const fraction = (v: number): number => v / 100;

  async function send(next: Keyframe[], what: string): Promise<void> {
    if (!property) return;
    const ok = await project.applyOps([keyframeOp(clip.id, property.id, next)]);
    if (ok) announce(what);
    else if (project.editError) reportEditError();
  }

  function addHere(): void {
    if (!property) return;
    const next = upsert(list, at, valueAt(list, at, fallback));
    if (!next) {
      announce(`A property can have at most ${MAX_KEYFRAMES} keyframes`);
      return;
    }
    void send(next, `Keyframe added at ${(playhead.time - clip.start).toFixed(1)} seconds`);
  }

  function setValue(index: number, shown: number): void {
    const k = list[index]!;
    void send(upsert(list, k.at, shown)!, `${property?.label} keyframe changed`);
  }

  function setTime(index: number, seconds: number): void {
    // `seconds` is into the clip as it plays; the engine keeps source seconds.
    const target = clip.in_point + seconds * (clip.speed ?? 1);
    void send(retime(list, index, target), 'Keyframe moved');
  }
</script>

<div class="keyframes" data-testid="keyframes-panel">
  {#if !property}
    <p class="hint">This clip has nothing to animate.</p>
  {:else}
    <Select
      label="Animate"
      value={property.id}
      options={specs.map((s) => ({ value: s.id, label: s.label }))}
      disabled={locked}
      onchange={(e) => (chosen = e.currentTarget.value as KeyframeProperty)}
    />
    <div class="actions">
      <Button
        variant="secondary"
        size="sm"
        data-testid="keyframe-add"
        disabled={locked || !onClip || here}
        onclick={addHere}
      >
        Add keyframe at playhead
      </Button>
      <Button
        variant="secondary"
        size="sm"
        data-testid="keyframe-clear"
        disabled={locked || list.length === 0}
        onclick={() => void send([], `${property.label} keyframes removed`)}
      >
        Remove all
      </Button>
    </div>
    {#if !onClip}
      <p class="hint">Move the playhead onto the clip to add a keyframe there.</p>
    {/if}
    {#if list.length === 0}
      <p class="hint" data-testid="keyframes-empty">
        No keyframes: {property.label.toLowerCase()} stays at one value. Add one at the playhead, then
        another somewhere else, and it changes smoothly between them.
      </p>
    {:else}
      <ul class="list" aria-label="{property.label} keyframes">
        {#each list as k, i (i)}
          <li data-testid="keyframe-row">
            <NumberField
              label="Time (s)"
              value={toTimeline(clip, k.at) - clip.start}
              rule={{ name: 'Time', min: -3600, max: 36000, unit: 's' }}
              disabled={locked}
              oncommit={(v) => setTime(i, v)}
            />
            <NumberField
              label="{property.label} (%)"
              value={k.value}
              rule={{
                name: property.label,
                min: percent(property.min),
                max: percent(property.max),
                unit: '%',
              }}
              toDisplay={percent}
              fromDisplay={fraction}
              disabled={locked}
              oncommit={(v) => setValue(i, v)}
            />
            <IconButton
              label="Remove keyframe"
              icon="trash"
              size="sm"
              disabled={locked}
              onclick={() => void send(removeAt(list, i), 'Keyframe removed')}
            />
          </li>
        {/each}
      </ul>
      <p class="hint">
        The value changes in a straight line between keyframes and holds before the first and after
        the last. Drag a diamond on the clip to move it in time.
      </p>
    {/if}
  {/if}
</div>

<style>
  .keyframes {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
  }

  .list {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    margin: 0;
    padding: 0;
    list-style: none;
  }

  li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
    align-items: end;
    gap: var(--space-2);
  }

  .hint {
    margin: 0;
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
  }
</style>
