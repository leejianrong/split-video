<script lang="ts">
  import { untrack } from 'svelte';
  import { announce } from '../../a11y/announce';
  import { baseName, formatClock } from '../../format';
  import { assets } from '../../state/assets.svelte';
  import { playhead } from '../../state/playhead.svelte';
  import { project } from '../../state/project.svelte';
  import { quickActions } from '../../state/quickActions.svelte';
  import { selection } from '../../state/selection.svelte';
  import { transcript } from '../../state/transcript.svelte';
  import { sourceToTimeline, timelineToSource } from '../../timeline/rangeMap';
  import { filterSegments, wordIndexAt } from '../../timeline/transcriptWords';
  import Button from '../../ui/Button.svelte';
  import ProgressBar from '../../ui/ProgressBar.svelte';
  import { EMPTY_COPY } from '../../shell/tabs';

  // The Transcript tab (ux-spec #left-tabs): what was said, as words you can click. It follows the playhead (the word
  // being spoken is highlighted and kept in view), searches the text, and a click moves the playhead to that word on
  // the timeline. Times in the transcript are seconds of the recording; the clips say where those are on the timeline.
  $effect(() => {
    if (assets.status === 'idle') void assets.load();
  });
  $effect(() => {
    if (assets.status === 'ready' && project.id) void assets.ensure(project.id);
  });

  const target = $derived(assets.byId(selection.assetId) ?? assets.byPath(project.id));
  const run = $derived(target ? quickActions.view(target.id, 'transcribe') : null);
  const running = $derived(
    run !== null &&
      (run.state === 'running' || run.state === 'queued' || run.state === 'submitting'),
  );
  const finished = $derived(run?.state === 'done');

  $effect(() => {
    const id = target?.id;
    // `finished` is read so the transcript is fetched again once a transcription job completes.
    void finished;
    if (id) untrack(() => void transcript.load(id));
    else untrack(() => transcript.reset());
  });
  $effect(() => () => transcript.reset());

  const clips = $derived(project.timeline?.tracks.flatMap((t) => t.clips) ?? []);
  let query = $state('');
  // Each segment with the position of its first word in the whole transcript, so a word's index is cheap to compare.
  const withBase = $derived.by(() => {
    let n = 0;
    return transcript.segments.map((segment) => {
      const base = n;
      n += segment.words.length;
      return { segment, base };
    });
  });
  const shown = $derived.by(() => {
    const keep = new Set(filterSegments(transcript.segments, query));
    return withBase.filter((r) => keep.has(r.segment));
  });

  // The word at the playhead, as a position in the whole transcript.
  const sourceTime = $derived(target ? timelineToSource(clips, target.id, playhead.time) : null);
  const currentIndex = $derived(
    sourceTime === null ? -1 : wordIndexAt(transcript.words, sourceTime),
  );
  const currentWord = $derived(currentIndex >= 0 ? transcript.words[currentIndex] : null);

  let listEl: HTMLElement | undefined = $state();
  $effect(() => {
    if (currentIndex < 0 || !listEl) return;
    const el = listEl.querySelector<HTMLElement>('[aria-current="true"]');
    el?.scrollIntoView?.({ block: 'nearest' });
  });

  function seekTo(time: number) {
    if (!target) return;
    const spot = sourceToTimeline(clips, target.id, time, time + 0.001)[0];
    if (!spot) {
      announce('That part of the recording is not on the timeline');
      return;
    }
    playhead.seek(spot.start);
    announce(`Playhead at ${formatClock(spot.start)}`);
  }

  const fixOf = (error: { message: string; fix: string }) =>
    error.fix && !error.message.includes(error.fix.slice(0, 40)) ? error.fix : '';
</script>

<section class="tab" aria-label="Transcript" data-testid="transcript-tab">
  <header class="head">
    <h2>Transcript</h2>
  </header>

  {#if target}
    <p class="muted caption">From <strong title={target.path}>{baseName(target.path)}</strong></p>
  {/if}

  {#if transcript.status === 'ready'}
    <label class="search">
      <span class="sr-only">Search the transcript</span>
      <input
        type="search"
        bind:value={query}
        placeholder="Search the words"
        data-testid="transcript-search"
      />
    </label>
    <p class="muted count" role="status" data-testid="transcript-count">
      {#if query.trim()}
        {shown.length} {shown.length === 1 ? 'passage' : 'passages'} found
      {:else}
        {transcript.words.length} words
      {/if}
    </p>
    <div class="list" bind:this={listEl} data-testid="transcript-list">
      {#each shown as { segment, base } (base)}
        <p class="segment" data-testid="transcript-segment">
          <button
            type="button"
            class="stamp"
            aria-label={`Go to ${formatClock(segment.start)}`}
            onclick={() => seekTo(segment.start)}
          >
            {formatClock(segment.start)}
          </button>
          {#each segment.words as word, i (i)}
            <button
              type="button"
              class="word"
              class:current={base + i === currentIndex}
              aria-current={base + i === currentIndex ? 'true' : undefined}
              data-testid="transcript-word"
              data-start={word.start}
              onclick={() => seekTo(word.start)}
            >
              {word.word.trim()}
            </button>
          {/each}
        </p>
      {:else}
        <p class="muted" data-testid="transcript-no-match">Nothing matches “{query.trim()}”.</p>
      {/each}
    </div>
    {#if currentWord}
      <p class="sr-only" role="status">{currentWord.word.trim()}</p>
    {/if}
  {:else if transcript.status === 'loading' || transcript.status === 'idle'}
    <p class="muted">{target ? 'Reading the transcript…' : EMPTY_COPY.transcript}</p>
  {:else if transcript.status === 'error'}
    <p class="error" role="alert" data-testid="transcript-error">{transcript.error}</p>
  {:else}
    <div class="empty" data-testid="panel-empty">
      <p class="lead">{EMPTY_COPY.transcript}</p>
      {#if running && run}
        <div class="notice" role="status" data-testid="transcript-running">
          <span>Transcribing</span>
          <ProgressBar value={run.fraction} label="Transcribing" />
          <Button size="sm" onclick={() => target && quickActions.cancel(target.id, 'transcribe')}>
            Cancel
          </Button>
        </div>
      {:else}
        {#if run?.state === 'error' && run.error}
          <p class="error" role="alert">{run.error.message} {fixOf(run.error)}</p>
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
  {/if}
</section>

<style>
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
  }

  .caption,
  .count {
    font-size: var(--font-size-xs);
  }

  .caption {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .caption strong {
    color: var(--color-text);
    font-weight: var(--font-weight-medium);
  }

  .search input {
    width: 100%;
    height: var(--control-height-sm);
    padding: 0 var(--space-2);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-md);
    background: var(--color-bg);
    color: var(--color-text);
  }

  .list {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    overflow-y: auto;
    line-height: 1.7;
  }

  .stamp {
    margin-right: var(--space-2);
    padding: 0;
    border: 0;
    background: none;
    color: var(--color-text-muted);
    font: inherit;
    font-size: var(--font-size-xs);
    font-variant-numeric: tabular-nums;
    cursor: pointer;
  }

  .word {
    margin-right: 0.25em;
    padding: 0 1px;
    border: 0;
    border-radius: var(--radius-sm);
    background: none;
    color: var(--color-text);
    font: inherit;
    cursor: pointer;
  }

  .word:hover {
    background: var(--color-surface-raised);
  }

  .word.current {
    background: var(--color-accent);
    color: var(--color-accent-text);
  }

  .empty {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-2);
    margin: var(--space-5) 0;
    color: var(--color-text-muted);
    text-align: center;
  }

  .notice {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    width: 100%;
  }

  .error {
    color: var(--color-danger);
  }
</style>
