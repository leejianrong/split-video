import {
  createShareApiV1ComposeProjectsNameSharesPost,
  listProjectsApiV1ComposeProjectsGet,
  listSharesApiV1ComposeProjectsNameSharesGet,
  revokeShareApiV1ComposeProjectsNameSharesShareIdDelete,
  sharedOpsApiV1ShareOpsPost,
  sharedProjectApiV1ShareProjectGet,
  sharedProxyUrlApiV1ShareAssetsAssetIdProxyUrlGet,
  ApiError,
  ifMatch,
  type ShareOut,
  type SharedProjectOut,
} from '../api/client';
import { toProjectError, type ProjectError } from './project.svelte';

/** The links of one project, for its owner (docs/hosted/sharing.md). A new link's token is shown once, here. */
export class ShareStore {
  /** The owner's named timeline projects: the ones a link can open. */
  projects = $state<string[]>([]);
  items = $state<ShareOut[]>([]);
  /** The link just made, with its token; cleared when the dialog closes. */
  created = $state<{ url: string; role: string } | null>(null);
  error = $state<ProjectError | null>(null);

  async loadProjects(): Promise<void> {
    try {
      const { data } = await listProjectsApiV1ComposeProjectsGet();
      this.projects = data.projects;
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }

  async load(name: string): Promise<void> {
    try {
      const { data } = await listSharesApiV1ComposeProjectsNameSharesGet({ path: { name } });
      this.items = data.shares;
      this.error = null;
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }

  async create(name: string, role: 'view' | 'edit', days: number): Promise<void> {
    try {
      const { data } = await createShareApiV1ComposeProjectsNameSharesPost({
        path: { name },
        body: { role, expires_in_days: days },
      });
      // The token goes in the fragment, which the browser never sends to a server or writes in an access log.
      this.created = { url: `${location.origin}/app/#/s/${data.token}`, role: data.role };
      this.error = null;
      await this.load(name);
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }

  async revoke(name: string, id: string): Promise<void> {
    try {
      await revokeShareApiV1ComposeProjectsNameSharesShareIdDelete({
        path: { name, share_id: id },
      });
      await this.load(name);
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }
}

export const shares = new ShareStore();

/** What a link holder sees: the one project, read-only or with writes, using the token as a bearer header. */
export class SharedViewStore {
  status = $state<'loading' | 'ready' | 'invalid' | 'error'>('loading');
  view = $state<SharedProjectOut | null>(null);
  message = $state('');
  playUrl = $state<string | null>(null);

  #headers(token: string) {
    return { Authorization: `Bearer ${token}` };
  }

  get canEdit(): boolean {
    return this.view?.role === 'edit';
  }

  async open(token: string): Promise<void> {
    this.status = 'loading';
    try {
      const { data } = await sharedProjectApiV1ShareProjectGet({ headers: this.#headers(token) });
      this.view = data;
      this.status = 'ready';
      await this.#loadPlayback(token);
    } catch (cause) {
      const error = cause instanceof ApiError ? cause : null;
      this.status = error?.status === 401 ? 'invalid' : 'error';
      this.message = toProjectError(cause).message;
    }
  }

  async #loadPlayback(token: string): Promise<void> {
    const first = this.view?.project.tracks.flatMap((t) => t.clips).find((c) => c.asset);
    if (!first) return;
    try {
      const { data } = await sharedProxyUrlApiV1ShareAssetsAssetIdProxyUrlGet({
        path: { asset_id: first.asset },
        headers: this.#headers(token),
      });
      this.playUrl = data.url;
    } catch {
      this.playUrl = null; // no preview made yet: the clip list still works
    }
  }

  /** Remove a clip with an edit link. The write carries the revision the page last saw; a 409 reloads. */
  async removeClip(token: string, clipId: string): Promise<void> {
    if (!this.view) return;
    try {
      await sharedOpsApiV1ShareOpsPost({
        body: { schema_version: 1, ops: [{ op: 'remove_clip', clip: clipId }] },
        headers: { ...this.#headers(token), ...ifMatch(this.view.project.revision ?? 0).headers },
      });
      this.message = '';
    } catch (cause) {
      const error = toProjectError(cause);
      this.message =
        cause instanceof ApiError && cause.isRevisionConflict
          ? 'The project changed while you were looking. It is reloaded; try again.'
          : `${error.message} ${error.fix ?? ''}`.trim();
    }
    await this.open(token);
  }
}

export const sharedView = new SharedViewStore();
