<script lang="ts">
  import InfoTip from '../ui/InfoTip.svelte';
  import { untrack } from 'svelte';
  import { canvasOf } from '../state/canvas';
  import { captions } from '../state/captions.svelte';
  import { exports } from '../state/exports.svelte';
  import { reportEditError } from '../state/editErrors';
  import { project } from '../state/project.svelte';
  import { ui } from '../state/ui.svelte';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import Dialog from '../ui/Dialog.svelte';
  import Select from '../ui/Select.svelte';
  import TextField from '../ui/TextField.svelte';
  import {
    defaultFolder,
    estimateSeconds,
    formatEstimate,
    MODES,
    PRESETS,
    type PresetId,
  } from './plan';
  import RenderQueue from './RenderQueue.svelte';

  // The export dialog (ux-spec #export): what to export, the settings, then Start export (N). The render queue sits
  // beside it. Closing the dialog changes nothing about the renders: they run on the server's job queue.
  $effect(() => void captions.ensureLoaded());
  const s = exports.settings;
  const fixed = $state({ preset: 'vertical-1080', fit: 'crop' });
  const files = $derived(exports.files);
  const shorts = $derived(s.mode === 'shorts');
  const folderDefault = $derived(project.id ? defaultFolder(project.id) : '');
  const estimate = $derived(formatEstimate(estimateSeconds(files, s)));
  const summary = $derived(
    [
      PRESETS.find((p) => p.id === (shorts ? 'vertical-1080' : s.preset))?.label,
      s.captions ? 'captions' : '',
    ]
      .filter(Boolean)
      .join(', '),
  );
  const canStart = $derived(files.length > 0 && !exports.starting);
  const presets = $derived(
    s.mode === 'segments' ? PRESETS : PRESETS.filter((p) => p.id !== 'original'),
  );
  const emptyText = $derived(
    s.mode === 'shorts'
      ? 'No highlights on the timeline yet. Make a short in the Highlights tab first.'
      : s.mode === 'segments'
        ? 'No included segments on the timeline.'
        : 'The timeline is empty.',
  );

  // The export starts from the project canvas, so it matches the preview; the picker below can still override it.
  const canvasPreset = $derived(canvasOf(project.canvas).preset as PresetId);
  $effect(() => {
    const preset = canvasPreset;
    untrack(() => {
      if (s.preset !== 'original') s.preset = preset;
    });
  });

  // Switching away from the stream copy (only segments have it) must not leave a preset the mode cannot show.
  $effect(() => {
    if (s.mode !== 'segments' && s.preset === 'original') s.preset = 'youtube-1080p';
  });

  /** Show what a short will be: the canvas goes 9:16 (a stored edit) and the fit to Crop to fill, in the preview too. */
  async function previewVertical() {
    s.fit = 'crop';
    if (project.canvas !== '9:16' && !(await project.setCanvas('9:16'))) reportEditError();
  }

  async function start() {
    await exports.start();
  }
</script>

<Dialog bind:open={ui.exportOpen} title="Export and render queue" width={920}>
  <div class="grid">
    <div class="settings">
      <fieldset class="modes">
        <legend>What to export</legend>
        {#each MODES as mode (mode.id)}
          <label class="mode" class:selected={s.mode === mode.id}>
            <input type="radio" name="export-mode" value={mode.id} bind:group={s.mode} />
            <span>
              <strong>{mode.label}</strong>
              <small>{mode.hint}</small>
            </span>
          </label>
        {/each}
      </fieldset>

      <div class="row">
        {#if shorts}
          <!-- Shorts are always vertical and cropped to fill: shown, not chosen. -->
          <Select
            label="Format"
            bind:value={fixed.preset}
            options={[{ value: 'vertical-1080', label: 'Vertical 1080x1920' }]}
            disabled
            data-testid="export-preset"
          />
          <Select
            label="If the shape differs"
            bind:value={fixed.fit}
            options={[{ value: 'crop', label: 'Crop to fill' }]}
            disabled
            data-testid="export-fit"
          />
        {:else}
          <Select
            label="Format"
            bind:value={s.preset}
            options={presets.map((p) => ({ value: p.id, label: p.label }))}
            data-testid="export-preset"
          />
          <Select
            label="If the shape differs"
            bind:value={s.fit}
            options={[
              { value: 'crop', label: 'Crop to fill' },
              { value: 'letterbox', label: 'Letterbox' },
            ]}
            disabled={s.preset === 'original'}
            data-testid="export-fit"
          />
        {/if}
      </div>

      {#if shorts}
        <div class="vertical" data-testid="export-vertical">
          <Button
            size="sm"
            variant="secondary"
            data-testid="preview-vertical"
            disabled={project.canvas === '9:16' && s.fit === 'crop'}
            onclick={previewVertical}
          >
            Preview the vertical crop
          </Button>
          <InfoTip label="About vertical shorts">
            Shorts are cropped to 9:16 to fill the frame. The preview shows that crop when the
            canvas is 9:16 and the fit is Crop to fill.
          </InfoTip>
        </div>
      {/if}

      <div class="with-tip">
        <Checkbox
          label="Burn in captions ({captions.current?.label ?? captions.look.style} style)"
          bind:checked={s.captions}
          disabled={s.preset === 'original' && !shorts}
          data-testid="export-captions"
        />
        <InfoTip label="About captions">
          Captions come from the recording's transcript; without one the file has none. Change the
          style in the Captions tab.
        </InfoTip>
      </div>

      <TextField
        label="Save to"
        bind:value={s.folder}
        placeholder={folderDefault}
        hint="A folder in the library. Empty uses the folder next to the recording."
        data-testid="export-folder"
      />
      <Checkbox label="Replace files that already exist" bind:checked={s.overwrite} />

      <p class="estimate" data-testid="export-estimate">
        {#if files.length > 0}
          Estimated time: {estimate}, up to 2 renders at once.
        {:else}
          {emptyText}
        {/if}
        <InfoTip label="About the export">Nothing leaves this machine.</InfoTip>
      </p>

      {#if exports.error}
        <p class="problem" role="alert" data-testid="export-error">
          {exports.error.message}
          {#if exports.error.fix}<strong>Fix:</strong> {exports.error.fix}{/if}
        </p>
      {/if}
    </div>

    <RenderQueue />
  </div>

  {#snippet footer()}
    <span class="summary">
      {summary}
    </span>
    <Button onclick={() => (ui.exportOpen = false)}>Close</Button>
    <Button variant="primary" disabled={!canStart} onclick={start} data-testid="start-export">
      Start export ({files.length})
    </Button>
  {/snippet}
</Dialog>

<style>
  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: var(--space-5);
    /* Each column scrolls on its own, so the queue stays in view while the settings are long (720 px windows). */
    height: min(560px, calc(100vh - 190px));
    min-height: 0;
  }
  .grid > :global(*) {
    overflow: auto;
    min-height: 0;
    padding-right: var(--space-1);
  }
  .row :global(select) {
    width: 100%;
  }
  .settings {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-width: 0;
  }
  fieldset {
    margin: 0;
    padding: 0;
    border: 0;
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  legend {
    padding: 0;
    margin-bottom: var(--space-2);
    font-size: var(--font-size-sm);
    color: var(--color-text-muted);
  }
  .mode {
    display: flex;
    gap: var(--space-2);
    align-items: flex-start;
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    cursor: pointer;
  }
  .mode.selected {
    border-color: var(--color-accent);
    background: var(--color-accent-subtle);
  }
  .mode small {
    display: block;
    color: var(--color-text-muted);
  }
  .mode input {
    margin-top: 3px;
    accent-color: var(--color-accent);
  }
  .row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: var(--space-3);
  }
  .vertical,
  .with-tip {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .estimate {
    margin: 0;
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
  }
  .estimate {
    color: var(--color-text);
  }
  .problem {
    margin: 0;
    color: var(--color-danger);
  }
  .problem strong {
    color: var(--color-text);
  }
  .summary {
    margin-right: auto;
    align-self: center;
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
  }
  @media (max-width: 1100px) {
    .grid {
      grid-template-columns: 1fr;
    }
  }
</style>
