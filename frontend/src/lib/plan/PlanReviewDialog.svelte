<script lang="ts">
  import InfoTip from '../ui/InfoTip.svelte';
  import { formatClock } from '../format';
  import { planReview } from '../state/planReview.svelte';
  import { toasts } from '../state/toasts.svelte';
  import { ui } from '../state/ui.svelte';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import Dialog from '../ui/Dialog.svelte';

  // Review a plan before it is applied (SPL-165): every section the plan keeps, with a toggle and editable edges; the
  // totals come from the engine's dry run. Apply replaces the timeline in one undoable edit.
  const r = $derived(planReview.summary);
  const status = $derived(
    r === null
      ? ''
      : r.status === 'on_target'
        ? 'on target'
        : `${formatClock(Math.abs(r.difference))} ${r.status === 'over_target' ? 'over' : 'under'}`,
  );

  const seconds = (event: Event) => Number((event.currentTarget as HTMLInputElement).value);

  async function apply() {
    if (await planReview.apply()) {
      ui.planReviewOpen = false;
    } else if (planReview.error) {
      toasts.error(`${planReview.error.message} ${planReview.error.fix}`.trim());
    }
  }
</script>

<Dialog bind:open={ui.planReviewOpen} title="Review the plan" width={720}>
  <div class="body" data-testid="plan-review">
    <ul class="spans" aria-label="Sections of the plan">
      {#each planReview.spans as span (span.id)}
        <li class:off={!span.included} data-testid="plan-span">
          <Checkbox
            label={span.title}
            checked={span.included}
            data-testid="plan-span-toggle"
            onchange={() => planReview.toggle(span.id)}
          />
          <label class="edge">
            <span class="sr-only">Start of {span.title}, seconds</span>
            <input
              type="number"
              min="0"
              step="0.1"
              value={span.start}
              data-testid="plan-span-start"
              onchange={(e) => planReview.edit(span.id, seconds(e), span.end)}
            />
          </label>
          <span aria-hidden="true">to</span>
          <label class="edge">
            <span class="sr-only">End of {span.title}, seconds</span>
            <input
              type="number"
              min="0"
              step="0.1"
              value={span.end}
              data-testid="plan-span-end"
              onchange={(e) => planReview.edit(span.id, span.start, seconds(e))}
            />
          </label>
        </li>
      {/each}
    </ul>
    <div class="settings">
      <label class="edge target">
        <span>Target length (seconds)</span>
        <input
          type="number"
          min="1"
          step="1"
          value={planReview.targetSeconds}
          data-testid="plan-target"
          onchange={(e) => planReview.setTarget(seconds(e))}
        />
      </label>
      <Checkbox
        label="Cut dead stretches inside the sections"
        checked={planReview.cutDead}
        onchange={(e) => planReview.setCutDead(e.currentTarget.checked)}
      />
    </div>
    <div class="totals-row">
      <p class="totals" role="status" aria-live="polite" data-testid="plan-totals">
        {#if r}
          <strong data-testid="plan-output">{formatClock(r.output)}</strong> kept in
          {r.sections}
          {r.sections === 1 ? 'section' : 'sections'}, {status} for a {formatClock(r.target)} target.
          Cut
          {formatClock(r.cut)}.
        {:else if planReview.loading}
          Checking the plan…
        {:else if planReview.included.length === 0}
          Every section is cut. Tick at least one to keep.
        {/if}
      </p>
      <InfoTip label="About the plan">
        These sections are kept, in recording order. Untick one to cut it, or change its edges.
        Nothing changes on the timeline until you apply; applying is one step you can undo.
      </InfoTip>
    </div>
    {#each planReview.report?.warnings ?? [] as warning, i (i)}
      <p class="note">{warning['message']}</p>
    {/each}
    {#if planReview.error}
      <p class="problem" role="alert" data-testid="plan-error">
        {planReview.error.message}
        {#if planReview.error.fix}<strong>Fix:</strong> {planReview.error.fix}{/if}
      </p>
    {/if}
  </div>

  {#snippet footer()}
    <Button onclick={() => (ui.planReviewOpen = false)}>Cancel</Button>
    <Button
      variant="primary"
      disabled={!planReview.canApply}
      onclick={apply}
      data-testid="plan-apply"
    >
      Apply to the timeline
    </Button>
  {/snippet}
</Dialog>

<style>
  .body {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .spans {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    max-height: 320px;
    margin: 0;
    padding: 0;
    overflow: auto;
    list-style: none;
  }
  li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 90px auto 90px;
    gap: var(--space-2);
    align-items: center;
  }
  li.off {
    color: var(--color-text-muted);
  }
  .edge input {
    width: 100%;
  }
  .target {
    display: flex;
    gap: var(--space-2);
    align-items: center;
  }
  .target input {
    width: 90px;
  }
  .settings {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-4);
    align-items: center;
  }
  .totals-row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-2);
  }

  .note,
  .totals {
    margin: 0;
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
  }
  .totals {
    color: var(--color-text);
  }
  .problem {
    margin: 0;
    color: var(--color-danger);
  }
  .problem strong {
    color: var(--color-text);
  }
</style>
