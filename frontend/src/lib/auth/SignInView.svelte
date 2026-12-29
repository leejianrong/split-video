<script lang="ts">
  import { onMount } from 'svelte';
  import { authConfigApiV1AuthConfigGet } from '../api/client';
  import { session } from '../state/session.svelte';
  import InfoTip from '../ui/InfoTip.svelte';
  import TextField from '../ui/TextField.svelte';

  // Hosted sign-in. Without an invite code it is one link that starts the identity provider's login
  // (GET /api/v1/auth/login, an OIDC redirect). When the server says sign-up is invite-gated
  // (GET /auth/config), a code field is shown and the button submits a form (POST /auth/login), so the
  // code travels in the request body and is never in a URL. `return_to` brings the person back to the page
  // they were on (a path on this server, the server checks it).
  const returnTo = location.pathname + location.search + location.hash;
  const href = `/api/v1/auth/login?return_to=${encodeURIComponent(returnTo)}`;
  let inviteGated = $state(false);
  let invite = $state('');
  const suspended = $derived(session.state.kind === 'signed-out' && session.state.suspended);

  onMount(async () => {
    try {
      const { data } = await authConfigApiV1AuthConfigGet();
      inviteGated = data.signup === 'invite';
    } catch {
      // No answer: the plain button still works, and the server says so if a code was needed.
    }
  });
</script>

<main class="page">
  <div class="signin" data-testid="sign-in">
    <h1>
      split-video
      <InfoTip label="About signing in">
        Your recordings and projects belong to your account, and no one else can open them. Access
        is by invitation: if the sign-in says you have no account, ask whoever invited you.
      </InfoTip>
    </h1>
    {#if suspended}
      <p class="notice" role="alert" data-testid="suspended">
        This account is suspended. Ask whoever invited you to lift it.
      </p>
    {/if}
    {#if inviteGated}
      <form class="invite" method="post" action="/api/v1/auth/login" data-testid="invite-form">
        <input type="hidden" name="return_to" value={returnTo} />
        <TextField
          label="Invite code"
          name="invite"
          bind:value={invite}
          autocomplete="off"
          spellcheck={false}
          hint="Only if you are new here. If you already have an account, leave it empty."
        />
        <button class="go" type="submit" data-testid="sign-in-link">Sign in</button>
      </form>
    {:else}
      <a class="go" {href} data-testid="sign-in-link">Sign in</a>
    {/if}
    <p class="legal" data-testid="legal-links">
      By signing in you agree to the <a href="/app/legal/terms.html">terms</a>. How your data is
      handled is in the <a href="/app/legal/privacy.html">privacy notice</a>.
    </p>
  </div>
</main>

<style>
  .page {
    min-height: 100vh;
    padding: var(--space-6) var(--space-4);
  }

  .signin {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-4);
    max-width: 420px;
    margin: var(--space-7) auto;
  }

  h1 {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    font-size: var(--font-size-xl);
  }

  .invite {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    align-self: stretch;
  }

  .legal {
    margin: 0;
    font-size: var(--font-size-xs);
    color: var(--color-text-muted);
  }
  .legal a {
    color: var(--color-accent);
  }

  .notice {
    padding: var(--space-3) var(--space-4);
    border-radius: var(--radius-md);
    background: var(--color-surface-raised);
    color: var(--color-text);
  }

  .go {
    border: 0;
    font: inherit;
    cursor: pointer;
    padding: var(--space-2) var(--space-5);
    border-radius: var(--radius-md);
    background: var(--color-accent);
    color: var(--color-accent-text);
    font-weight: var(--font-weight-bold);
    text-decoration: none;
  }
  .go:hover {
    background: var(--color-accent-hover);
  }
</style>
