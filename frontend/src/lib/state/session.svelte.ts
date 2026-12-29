import {
  ApiError,
  getSessionApiV1AuthSessionGet,
  logoutApiV1AuthLogoutPost,
  onUnauthorized,
  setCsrfToken,
  whoamiApiV1WhoamiGet,
  type AuthSessionOut,
} from '../api/client';

/**
 * Who is using the app. `local` is today's editor: `GET /whoami` answers 200 with the `local` principal, so there is
 * nothing to sign in to and nothing changes (the probe is a request the app makes anyway, so local mode logs nothing
 * new). Otherwise the deployment is hosted: a 401 is `signed-out` (the sign-in screen), anything else `signed-in`, with the
 * account and CSRF token from `GET /auth/session` (docs/hosted/identity.md).
 */
export type SessionState =
  | { kind: 'checking' }
  | { kind: 'local' }
  | { kind: 'signed-out'; suspended?: boolean }
  | { kind: 'signed-in'; account: AuthSessionOut['account'] };

export class SessionStore {
  state = $state<SessionState>({ kind: 'checking' });

  /** Hosted deployments (signed in or out); false in local mode and while the first answer is pending. */
  get hosted(): boolean {
    return this.state.kind === 'signed-in' || this.state.kind === 'signed-out';
  }

  async load(): Promise<void> {
    try {
      const { data: who } = await whoamiApiV1WhoamiGet();
      if (who.kind !== 'user') {
        this.state = { kind: 'local' };
        return;
      }
      const { data } = await getSessionApiV1AuthSessionGet();
      setCsrfToken(data.csrf_token ?? null);
      this.state = { kind: 'signed-in', account: data.account };
    } catch (cause) {
      setCsrfToken(null);
      if (cause instanceof ApiError && cause.status === 401) this.state = { kind: 'signed-out' };
      // A genuine session of a suspended account: show why, not a bare sign-in.
      else if (cause instanceof ApiError && cause.code === 'account.suspended')
        this.state = { kind: 'signed-out', suspended: true };
      // Any other failure (server down, a deployment that has a token but no sign-in) leaves the app to show its own errors.
      else this.state = { kind: 'local' };
    }
  }

  /** The server says the session is over (any 401 once signed in). */
  expired(): void {
    if (this.state.kind === 'signed-in') {
      setCsrfToken(null);
      this.state = { kind: 'signed-out' };
    }
  }

  async signOut(): Promise<void> {
    try {
      await logoutApiV1AuthLogoutPost();
    } catch {
      // the cookie may already be gone; the screen below is right either way
    }
    setCsrfToken(null);
    this.state = { kind: 'signed-out' };
  }
}

export const session = new SessionStore();
onUnauthorized(() => session.expired());
