<script lang="ts">
  import { trash } from '../state/trash.svelte';
  import { session } from '../state/session.svelte';
  import { hrefTo } from '../state/route';
  import PageFrame from '../shell/PageFrame.svelte';
  import Button from '../ui/Button.svelte';
  import Icon from '../ui/icons/Icon.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import { formatBytes } from '../upload/format';

  // The trash: what was deleted in the last 7 days (GET /api/v1/trash), with Restore and Empty now. Hosted only.
  $effect(() => {
    if (session.hosted) void trash.load();
  });

  const daysLeft = (expires: number) =>
    Math.max(0, Math.ceil((expires * 1000 - Date.now()) / 86_400_000));
</script>

<PageFrame title="Trash">
  <div class="trash">
    <div class="head">
      <h1>
        Trash
        <InfoTip label="About the trash">
          Deleted projects and recordings stay here for {trash.retentionDays} days, then they are removed
          for good. A recording in the trash still counts against your storage until it is removed. Emptying
          one frees the room at once.
        </InfoTip>
      </h1>
      <a class="back" href={hrefTo({ view: 'library', dir: '' })}>
        <Icon name="folder" size={16} /> Back to the library
      </a>
    </div>

    {#if !session.hosted}
      <div class="status" data-testid="trash-unavailable">
        <p><strong>There is no trash on this server.</strong></p>
        <p>The editor never deletes your files here, so there is nothing to restore.</p>
      </div>
    {:else if trash.status === 'loading' || trash.status === 'idle'}
      <p class="status" role="status">Loading the trash…</p>
    {:else if trash.status === 'error'}
      <div class="status" role="alert" data-testid="trash-error">
        <p><strong>Could not load the trash.</strong> {trash.error?.message}</p>
        <Button onclick={() => trash.load()}>Try again</Button>
      </div>
    {:else if trash.items.length === 0}
      <div class="status" data-testid="trash-empty">
        <p><strong>The trash is empty.</strong></p>
      </div>
    {:else}
      <ul class="items" data-testid="trash-list">
        {#each trash.items as item (item.id)}
          <li class="item" data-testid="trash-item" data-id={item.id}>
            <Icon name={item.kind === 'asset' ? 'video' : 'folder'} size={20} />
            <span class="name">{item.name}</span>
            <span class="meta">
              {item.kind === 'asset' ? `Recording, ${formatBytes(item.size)}` : 'Project'}
              · {daysLeft(item.expires_at)} days left
            </span>
            <Button size="sm" onclick={() => trash.restore(item)} data-testid="trash-restore">
              Restore
            </Button>
            <Button
              size="sm"
              variant="danger"
              aria-label={`Empty ${item.name} now`}
              onclick={() => trash.empty(item)}
              data-testid="trash-empty-now"
            >
              Empty now
            </Button>
          </li>
        {/each}
      </ul>
    {/if}
  </div>
</PageFrame>

<style>
  .trash {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    max-width: 840px;
    margin: 0 auto;
  }
  .head {
    display: flex;
    align-items: baseline;
    gap: var(--space-4);
  }
  h1 {
    font-size: var(--font-size-xl);
  }
  .back {
    margin-left: auto;
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    color: var(--color-accent);
  }
  .items {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .item {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    padding: var(--space-3) var(--space-4);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    background: var(--color-surface);
  }
  .name {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .meta {
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
  }
  .status {
    padding: var(--space-6);
    border: 1px dashed var(--color-border-strong);
    border-radius: var(--radius-lg);
    text-align: center;
    color: var(--color-text-muted);
  }
  .status p {
    margin: 0 0 var(--space-2);
  }
  .status strong {
    color: var(--color-text);
  }
</style>
