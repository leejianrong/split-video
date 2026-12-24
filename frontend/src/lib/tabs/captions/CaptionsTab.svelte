<script lang="ts">
  import InfoTip from '../../ui/InfoTip.svelte';
  import { untrack } from 'svelte';
  import { announce } from '../../a11y/announce';
  import { assets } from '../../state/assets.svelte';
  import { captions, type CaptionStyleInfo } from '../../state/captions.svelte';
  import { project } from '../../state/project.svelte';
  import { quickActions } from '../../state/quickActions.svelte';
  import { selection } from '../../state/selection.svelte';
  import { transcript } from '../../state/transcript.svelte';
  import { ui } from '../../state/ui.svelte';
  import Button from '../../ui/Button.svelte';
  import Select from '../../ui/Select.svelte';
  import Slider from '../../ui/Slider.svelte';
  import TranscribeNotice from '../TranscribeNotice.svelte';

  // The Captions tab (ux-spec #left-tabs): pick the look of burned-in captions from the engine's styles and, if you
  // like, move them or change their size. The choice is remembered by the browser and used by the next export
  // (Export > Burn in captions); the words come from the recording's transcript.
  $effect(() => void captions.ensureLoaded());

  // Whether there is a transcript to make captions from: no transcript is an empty state with Transcribe (ux-spec
  // #empty-states). The Transcript tab reads the same store; the one that is open reads it.
  $effect(() => {
    if (assets.status === 'idle') void assets.load();
  });
  $effect(() => {
    if (assets.status === 'ready' && project.id) void assets.ensure(project.id);
  });
  const target = $derived(assets.byId(selection.assetId) ?? assets.byPath(project.id));
  const finished = $derived(
    target ? quickActions.view(target.id, 'transcribe')?.state === 'done' : false,
  );
  $effect(() => {
    const id = target?.id;
    void finished; // read again once a transcription finishes
    if (id) untrack(() => void transcript.load(id));
    else untrack(() => transcript.reset());
  });
  $effect(() => () => transcript.reset());

  const current = $derived(captions.current);
  const position = $derived(captions.look.position || current?.position || 'bottom');
  const size = $derived(captions.look.size ?? current?.font_size ?? 0.045);
  const POSITION_LABEL: Record<string, string> = {
    top: 'Top',
    middle: 'Middle',
    bottom: 'Lower third',
  };

  /** A sample of the style in CSS: its colours, box or outline, weight and case. */
  function sampleStyle(s: CaptionStyleInfo): string {
    const outline = s.box
      ? ''
      : `text-shadow: -1px -1px 0 ${s.outline}, 1px -1px 0 ${s.outline}, -1px 1px 0 ${s.outline}, 1px 1px 0 ${s.outline};`;
    return [
      `color: ${s.primary}`,
      s.box ? `background: ${s.outline}` : '',
      `font-weight: ${s.bold ? 800 : 500}`,
      s.uppercase ? 'text-transform: uppercase' : '',
      outline,
    ]
      .filter(Boolean)
      .join('; ');
  }

  function pick(style: CaptionStyleInfo) {
    captions.set({ style: style.name });
    announce(`${style.label} captions`);
  }
</script>

<section class="tab" aria-label="Captions" data-testid="captions-tab">
  <h2 class="with-tip">
    Caption style
    <InfoTip label="About captions">
      Burned in when you export with captions. They are made from the transcript.
    </InfoTip>
  </h2>
  {#if target && transcript.status === 'missing'}
    <TranscribeNotice message="Captions are made from the transcript." />
  {/if}

  {#if captions.status === 'error'}
    <p class="error" role="alert">The caption styles could not be read.</p>
    <Button size="sm" onclick={() => ((captions.status = 'idle'), captions.ensureLoaded())}>
      Retry
    </Button>
  {:else}
    <div class="styles" role="radiogroup" aria-label="Caption style">
      {#each captions.styles as style (style.name)}
        <button
          type="button"
          role="radio"
          class="style"
          aria-checked={captions.look.style === style.name}
          data-testid="caption-style"
          data-style={style.name}
          onclick={() => pick(style)}
        >
          <span class="sample" aria-hidden="true">
            <span class="text" style={sampleStyle(style)}>
              The <span style:color={style.highlight}>spoken</span> word
            </span>
          </span>
          <span class="name">{style.label}</span>
          <span class="desc muted">{style.description}</span>
        </button>
      {/each}
    </div>

    {#if current}
      <div class="options">
        <Select
          label="Position"
          value={position}
          options={captions.positions.map((p) => ({ value: p, label: POSITION_LABEL[p] ?? p }))}
          onchange={(event) => captions.set({ position: event.currentTarget.value })}
          data-testid="caption-position"
        />
        <Slider
          label="Size"
          min={captions.sizeRange[0]}
          max={captions.sizeRange[1]}
          step={0.001}
          format={(v) => `${(v * 100).toFixed(1)}%`}
          value={size}
          oninput={(event) => captions.set({ size: Number(event.currentTarget.value) })}
          data-testid="caption-size"
        />
        <div class="actions">
          <Button
            size="sm"
            variant="ghost"
            disabled={captions.look.position === '' && captions.look.size === null}
            onclick={() => captions.set({ position: '', size: null })}
          >
            Reset to the style
          </Button>
          <Button size="sm" variant="ghost" onclick={() => (ui.exportOpen = true)}>Export…</Button>
        </div>
      </div>
    {/if}
  {/if}
</section>

<style>
  .with-tip {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }

  .tab {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-height: 100%;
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

  .muted {
    color: var(--color-text-muted);
    font-size: var(--font-size-xs);
  }

  .error {
    color: var(--color-danger);
  }

  .styles {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }

  .style {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    padding: var(--space-3);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-lg);
    background: var(--color-surface-raised);
    color: var(--color-text);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  .style[aria-checked='true'] {
    border-color: var(--color-accent);
    outline: 1px solid var(--color-accent);
  }

  .sample {
    display: flex;
    align-items: center;
    justify-content: center;
    height: 52px;
    border-radius: var(--radius-md);
    background: linear-gradient(135deg, var(--color-sample-from), var(--color-sample-to));
  }

  .text {
    padding: 2px 6px;
    font-size: 15px;
  }

  .name {
    font-weight: var(--font-weight-medium);
  }

  .options {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }

  .actions {
    display: flex;
    justify-content: space-between;
  }
</style>
