<script lang="ts">
  import { shares } from '../state/shares.svelte';
  import Button from '../ui/Button.svelte';
  import Dialog from '../ui/Dialog.svelte';
  import Select from '../ui/Select.svelte';
  import TextField from '../ui/TextField.svelte';

  // Share one project by link (docs/hosted/sharing.md): pick a role and a lifetime, copy the link (shown once), and
  // revoke any link in the list. Hosted only; the caller decides whether to show the button.
  let { open = $bindable(false) }: { open: boolean } = $props();

  let name = $state('');

  let role = $state('view');
  let days = $state('7');
  let copied = $state(false);

  $effect(() => {
    if (!open) shares.created = null;
    else void shares.loadProjects();
  });
  $effect(() => {
    if (!name && shares.projects.length) name = shares.projects[0] ?? '';
  });
  $effect(() => {
    if (open && name) void shares.load(name);
  });

  async function copy() {
    if (!shares.created) return;
    await navigator.clipboard?.writeText(shares.created.url);
    copied = true;
  }

  const when = (seconds: number) => new Date(seconds * 1000).toLocaleDateString();
</script>

<Dialog
  bind:open
  title="Share a project"
  description="Anyone with the link can open the project without an account, until it expires or you revoke it."
>
  {#if shares.projects.length === 0}
    <p data-testid="share-none">
      You have no timeline projects to share yet. Make one with the command line or an agent (<code>
        split-video compose new NAME
      </code>).
    </p>
  {:else}
    <div class="form">
      <Select
        label="Project"
        bind:value={name}
        options={shares.projects.map((p) => ({ value: p, label: p }))}
        data-testid="share-project"
      />
      <Select
        label="They can"
        bind:value={role}
        options={[
          { value: 'view', label: 'View only' },
          { value: 'edit', label: 'Edit (trim and rearrange, not add recordings)' },
        ]}
        data-testid="share-role"
      />
      <TextField
        label="Expires after (days, 1 to 90)"
        type="number"
        min="1"
        max="90"
        bind:value={days}
      />
      <Button
        variant="primary"
        onclick={() => {
          copied = false;
          void shares.create(name, role as 'view' | 'edit', Number(days));
        }}
        data-testid="share-create"
      >
        Create link
      </Button>
    </div>
  {/if}

  {#if shares.error}
    <p class="error" role="alert" data-testid="share-error">
      {shares.error.message}
      {shares.error.fix}
    </p>
  {/if}

  {#if shares.created}
    <div class="created" data-testid="share-created">
      <TextField
        label="Link (shown once)"
        value={shares.created.url}
        readonly
        data-testid="share-url"
      />
      <Button onclick={copy} data-testid="share-copy">{copied ? 'Copied' : 'Copy link'}</Button>
    </div>
  {/if}

  <ul class="links" data-testid="share-list">
    {#each shares.items as item (item.id)}
      <li data-testid="share-item" data-status={item.status}>
        <span>{item.role === 'edit' ? 'Edit' : 'View'} link {item.prefix}…</span>
        <span class="meta">
          {item.status === 'active' ? `until ${when(item.expires_at)}` : item.status}
        </span>
        {#if item.status === 'active'}
          <Button
            size="sm"
            variant="danger"
            aria-label={`Revoke link ${item.prefix}`}
            onclick={() => shares.revoke(name, item.id)}
            data-testid="share-revoke"
          >
            Revoke
          </Button>
        {/if}
      </li>
    {/each}
  </ul>
</Dialog>

<style>
  .form,
  .created {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    margin-bottom: var(--space-4);
  }
  .links {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .links li {
    display: flex;
    align-items: center;
    gap: var(--space-3);
  }
  .links li span:first-child {
    flex: 1;
    font-family: var(--font-mono);
  }
  .meta {
    color: var(--color-text-muted);
    font-size: var(--font-size-sm);
  }
  .error {
    color: var(--color-danger-text, var(--color-danger));
  }
</style>
