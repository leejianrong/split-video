import { getProxyUrlApiV1AssetsAssetIdProxyUrlGet, type PlaybackUrlOut } from '../api/client';

/**
 * Where a `<video>` reads an asset from (docs/hosted/preview-path.md).
 *
 * Local mode never asks: it plays `GET /media/asset/{id}` through the editor, as it always did. A hosted deployment keeps
 * the media in an object store, so once an asset has its 640 px proxy the API hands out a presigned GET for that one
 * file (`GET /assets/{id}/proxy/url`, 15 minutes) and the browser streams it from storage with `Range` requests. Until the
 * proxy exists the original plays through the API, which is slower but works. The URL is cached per asset and asked for
 * again when it has under `REFRESH_BEFORE_MS` left, so a long session never plays from an expired one.
 */
export const REFRESH_BEFORE_MS = 5 * 60_000;

export type FetchPlaybackUrl = (assetId: string) => Promise<PlaybackUrlOut>;

const fromApi: FetchPlaybackUrl = async (assetId) =>
  (await getProxyUrlApiV1AssetsAssetIdProxyUrlGet({ path: { asset_id: assetId } })).data;

export const mediaUrl = (assetId: string): string =>
  `/api/v1/media/asset/${encodeURIComponent(assetId)}`;

export class PlaybackUrls {
  readonly #fetch: FetchPlaybackUrl;
  readonly #now: () => number;
  readonly #cache = new Map<string, { url: string; expiresAt: number }>();
  readonly #inflight = new Map<string, Promise<string>>();

  constructor(fetchUrl: FetchPlaybackUrl = fromApi, now: () => number = Date.now) {
    this.#fetch = fetchUrl;
    this.#now = now;
  }

  /**
   * The URL to play `assetId` from. `hosted` and `hasProxy` say whether a presigned proxy can exist; otherwise (or when
   * the lookup fails, e.g. a 404 before the proxy job ran) it is the API's own media route.
   */
  resolve(assetId: string, options: { hosted: boolean; hasProxy: boolean }): Promise<string> {
    if (!options.hosted || !options.hasProxy) return Promise.resolve(mediaUrl(assetId));
    const cached = this.#cache.get(assetId);
    if (cached && cached.expiresAt - this.#now() > REFRESH_BEFORE_MS) {
      return Promise.resolve(cached.url);
    }
    const pending = this.#inflight.get(assetId);
    if (pending) return pending;
    const request = this.#fetch(assetId)
      .then((found) => {
        // A presigned URL has an expiry; an API path (`direct: false`) does not, so it is not cached.
        if (found.expires_in) {
          this.#cache.set(assetId, {
            url: found.url,
            expiresAt: this.#now() + found.expires_in * 1000,
          });
        }
        return found.url;
      })
      .catch(() => mediaUrl(assetId))
      .finally(() => this.#inflight.delete(assetId));
    this.#inflight.set(assetId, request);
    return request;
  }

  forget(assetId: string): void {
    this.#cache.delete(assetId);
  }
}

export const playbackUrls = new PlaybackUrls();
