<script lang="ts">
  import { assets } from '../state/assets.svelte';
  import { session } from '../state/session.svelte';
  import Button from '../ui/Button.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import { formatBytes } from './format';
  import { resumeStore } from './uploadApi';

  // Uploads that were cut off by a reload or a closed tab. A browser cannot reopen a file by itself, so the person
  // chooses it again; the upload then continues where it stopped and skips the parts the server already holds.
  let { onChoose }: { onChoose: () => void } = $props();

  const pending = $derived.by(() => {
    void assets.uploads.length; // a file chosen again leaves this list
    return session.hosted
      ? resumeStore
          .pending()
          .filter((p) => !assets.uploads.some((u) => u.name === p.name && u.size === p.size))
      : [];
  });
</script>

{#if pending.length > 0}
  <div class="pending" data-testid="pending-uploads">
    <div class="head">
      <strong>Unfinished uploads</strong>
      <InfoTip label="About unfinished uploads">
        These were interrupted. Choose the same file again and it continues where it stopped: the
        parts already uploaded are not sent twice.
      </InfoTip>
      <Button size="sm" variant="secondary" onclick={onChoose}>Choose file</Button>
    </div>
    <ul>
      {#each pending as p (p.key)}
        <li><span class="name">{p.name}</span> <span class="size">{formatBytes(p.size)}</span></li>
      {/each}
    </ul>
  </div>
{/if}

<style>
  .pending {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--color-border-strong);
    border-radius: var(--radius-md);
    font-size: var(--font-size-sm);
  }
  .head {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .head :global(button:last-child) {
    margin-left: auto;
  }
  ul {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  li {
    display: flex;
    gap: var(--space-2);
    justify-content: space-between;
  }
  .name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .size {
    color: var(--color-text-muted);
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
  }
</style>
