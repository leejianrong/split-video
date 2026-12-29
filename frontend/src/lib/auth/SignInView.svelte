<script lang="ts">
  import InfoTip from '../ui/InfoTip.svelte';

  // Hosted sign-in: one button that starts the identity provider's login (GET /api/v1/auth/login, an OIDC redirect).
  // `return_to` brings the person back to the page they were on (a path on this server, the server checks it).
  const href = $derived(
    `/api/v1/auth/login?return_to=${encodeURIComponent(location.pathname + location.search + location.hash)}`,
  );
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
    <a class="go" {href} data-testid="sign-in-link">Sign in</a>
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

  .go {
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
