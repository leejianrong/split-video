<script lang="ts">
  import { sharedView } from '../state/shares.svelte';
  import Button from '../ui/Button.svelte';

  // What someone with a share link sees: the one shared project, read-only, or with Remove for an edit link. It has no
  // library, no account and no navigation: the link opens this project and nothing else.
  let { token }: { token: string } = $props();

  $effect(() => {
    void sharedView.open(token);
  });

  const clips = $derived(
    sharedView.view?.project.tracks.flatMap((t) =>
      t.clips.map((c) => ({ ...c, track: `${t.kind} ${t.index}` })),
    ) ?? [],
  );
</script>

<main class="shared">
  {#if sharedView.status === 'loading'}
    <p role="status">Opening the shared project…</p>
  {:else if sharedView.status === 'invalid'}
    <div class="notice" role="alert" data-testid="share-invalid">
      <h1>This link no longer works</h1>
      <p>It has expired or the owner revoked it. Ask them for a new one.</p>
    </div>
  {:else if sharedView.status === 'error' || !sharedView.view}
    <div class="notice" role="alert">
      <h1>Could not open the project</h1>
      <p>{sharedView.message}</p>
    </div>
  {:else}
    <header>
      <h1>{sharedView.view.project.name}</h1>
      <span class="role" data-testid="share-role-badge">
        {sharedView.canEdit ? 'You can edit' : 'View only'}
      </span>
    </header>
    {#if sharedView.playUrl}
      <!-- svelte-ignore a11y_media_has_caption -->
      <video src={sharedView.playUrl} controls preload="metadata" data-testid="shared-player"
      ></video>
    {/if}
    {#if sharedView.message}
      <p class="error" role="alert" data-testid="share-message">{sharedView.message}</p>
    {/if}
    <ul class="clips" data-testid="shared-clips">
      {#each clips as clip (clip.id)}
        <li data-testid="shared-clip" data-clip={clip.id}>
          <span class="track">{clip.track}</span>
          <span class="name">{clip.source || clip.id}</span>
          <span class="time">{clip.start.toFixed(1)}s to {clip.end.toFixed(1)}s</span>
          {#if sharedView.canEdit}
            <Button
              size="sm"
              variant="danger"
              aria-label={`Remove clip ${clip.source || clip.id}`}
              onclick={() => sharedView.removeClip(token, clip.id)}
              data-testid="shared-remove"
            >
              Remove
            </Button>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
</main>

<style>
  .shared {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    max-width: 840px;
    margin: 0 auto;
    padding: var(--space-6) var(--space-4);
  }
  header {
    display: flex;
    align-items: baseline;
    gap: var(--space-4);
  }
  h1 {
    font-size: var(--font-size-xl);
  }
  .role {
    margin-left: auto;
    color: var(--color-text-muted);
  }
  video {
    width: 100%;
    background: var(--color-bg);
    border-radius: var(--radius-md);
  }
  .clips {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .clips li {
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
  .track,
  .time {
    color: var(--color-text-muted);
    font-family: var(--font-mono);
    font-size: var(--font-size-sm);
  }
  .notice {
    padding: var(--space-6);
    border: 1px dashed var(--color-border-strong);
    border-radius: var(--radius-lg);
    text-align: center;
  }
  .error {
    color: var(--color-danger-text, var(--color-danger));
  }
</style>
