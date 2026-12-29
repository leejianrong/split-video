<script lang="ts">
  import {
    closeAccountApiV1AccountClosePost,
    exportAccountApiV1AccountExportGet,
  } from '../api/client';
  import { session } from '../state/session.svelte';
  import { toProjectError } from '../state/project.svelte';
  import { hrefTo } from '../state/route';
  import PageFrame from '../shell/PageFrame.svelte';
  import Button from '../ui/Button.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import TextField from '../ui/TextField.svelte';

  // Your account (hosted): take your data out, or close the account. Both are the server's own routes
  // (GET /api/v1/account/export, POST /api/v1/account/close); the data is deleted 30 days after closing.
  const accountId = $derived(session.state.kind === 'signed-in' ? session.state.account.id : '');
  let exporting = $state(false);
  let exported = $state<string | null>(null);
  let exportError = $state<string | null>(null);
  let confirm = $state('');
  let closing = $state(false);
  let closeError = $state<string | null>(null);
  const confirmed = $derived(accountId !== '' && confirm.trim() === accountId);

  async function exportData() {
    exporting = true;
    exportError = null;
    exported = null;
    try {
      const { data } = await exportAccountApiV1AccountExportGet();
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'split-video-export.json';
      link.click();
      URL.revokeObjectURL(url);
      exported = `Saved split-video-export.json: ${data.media.length} files and your projects. The links inside expire in ${Math.round(data.expires_in / 60)} minutes.`;
    } catch (cause) {
      const error = toProjectError(cause);
      exportError = `${error.message} ${error.fix ?? ''}`.trim();
    } finally {
      exporting = false;
    }
  }

  async function closeAccount() {
    if (!confirmed) return;
    closing = true;
    closeError = null;
    try {
      await closeAccountApiV1AccountClosePost({ body: { confirm: confirm.trim() } });
      await session.signOut();
    } catch (cause) {
      const error = toProjectError(cause);
      closeError = `${error.message} ${error.fix ?? ''}`.trim();
    } finally {
      closing = false;
    }
  }
</script>

<PageFrame title="Settings">
  <div class="settings">
    <div class="head">
      <h1>Your account</h1>
      <a class="back" href={hrefTo({ view: 'library', dir: '' })}>Back to the library</a>
    </div>

    {#if session.state.kind !== 'signed-in'}
      <p class="status" data-testid="settings-unavailable">
        Accounts exist on hosted servers only. This one has none.
      </p>
    {:else}
      <section class="card" data-testid="export-section">
        <h2>
          Export my data
          <InfoTip label="About the export">
            One file with your projects (they open in any split-video) and a time-limited download
            link for each of your recordings and renders. Ask again for fresh links when they
            expire.
          </InfoTip>
        </h2>
        <Button onclick={exportData} disabled={exporting} data-testid="export-data">
          {exporting ? 'Preparing…' : 'Export my data'}
        </Button>
        {#if exported}<p class="ok" role="status">{exported}</p>{/if}
        {#if exportError}<p class="err" role="alert">{exportError}</p>{/if}
      </section>

      <section class="card danger" data-testid="delete-section">
        <h2>
          Delete my account
          <InfoTip label="About deleting your account">
            You are signed out at once and your keys stop working. Your recordings, projects and
            renders are deleted 30 days later. Until then an operator can reopen the account if you
            ask. Export first if you want a copy.
          </InfoTip>
        </h2>
        <TextField
          label={`Type your account id to confirm: ${accountId}`}
          bind:value={confirm}
          autocomplete="off"
          spellcheck={false}
          data-testid="confirm-account-id"
        />
        <Button
          variant="danger"
          onclick={closeAccount}
          disabled={!confirmed || closing}
          data-testid="delete-account"
        >
          {closing ? 'Deleting…' : 'Delete my account'}
        </Button>
        {#if closeError}<p class="err" role="alert">{closeError}</p>{/if}
      </section>
    {/if}
  </div>
</PageFrame>

<style>
  .settings {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    max-width: 640px;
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
  h2 {
    font-size: var(--font-size-lg);
    margin: 0;
  }
  .back {
    margin-left: auto;
    color: var(--color-accent);
  }
  .card {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-3);
    padding: var(--space-4);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    background: var(--color-surface);
  }
  .card.danger {
    border-color: var(--color-danger);
  }
  .ok {
    margin: 0;
    color: var(--color-text-muted);
  }
  .err {
    margin: 0;
    color: var(--color-danger);
  }
  .status {
    color: var(--color-text-muted);
  }
</style>
