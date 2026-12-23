<script lang="ts">
  import { formatClock } from '../format';

  // The signature readout (docs/DESIGN.md#signature): the playhead time on a recessed display in the data face, tungsten
  // digits, the zero padding that carries no information dimmed, and the length after a slash. The text is the same
  // as plain "h:mm:ss / h:mm:ss", so a screen reader and a test read it unchanged.
  let { seconds, total, ...rest }: { seconds: number; total?: number; 'data-testid'?: string } =
    $props();

  const text = $derived(formatClock(seconds));
  const lit = $derived(
    Math.min(text.search(/[1-9]/) === -1 ? text.length : text.search(/[1-9]/), text.length - 2),
  );
</script>

<span class="timecode" {...rest}>
  <span class="now">
    <span class="dim">{text.slice(0, lit)}</span>{text.slice(lit)}
  </span>{#if total !== undefined}<span class="total"> / {formatClock(total)}</span>{/if}
</span>

<style>
  .timecode {
    display: inline-flex;
    align-items: baseline;
    gap: var(--space-1);
    padding: var(--space-1) var(--space-3);
    border: 1px solid var(--color-readout-edge);
    border-radius: var(--radius-md);
    background: var(--color-readout-bg);
    box-shadow: inset 0 2px 4px rgb(0 0 0 / 60%);
    font-family: var(--font-mono);
    font-size: var(--font-size-lg);
    font-weight: var(--font-weight-medium);
    font-variant-numeric: tabular-nums;
    white-space: pre;
  }
  .now {
    color: var(--color-accent);
  }
  .dim {
    color: var(--color-readout-dim);
  }
  .total {
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
    font-weight: var(--font-weight-normal);
  }
</style>
