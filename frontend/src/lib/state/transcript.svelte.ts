import {
  ApiError,
  getTranscriptApiV1AssetsAssetIdTranscriptGet,
  type TranscriptOut,
  type TranscriptSegmentOut,
} from '../api/client';

export type TranscriptStatus = 'idle' | 'loading' | 'ready' | 'missing' | 'error';

/**
 * The stored transcript of one recording (ux-spec #left-tabs, Transcript). Read-only: the words are the engine's, so the
 * tab only fetches them. A 404 means "not transcribed yet" and is a state, not an error.
 */
export class TranscriptStore {
  assetId = $state<string | null>(null);
  status = $state<TranscriptStatus>('idle');
  segments = $state<TranscriptSegmentOut[]>([]);
  error = $state<string | null>(null);
  #token = 0;

  /** Every word of every segment in order, for finding the current one. */
  words = $derived(this.segments.flatMap((s) => s.words));

  async load(assetId: string): Promise<void> {
    const token = ++this.#token;
    this.assetId = assetId;
    this.status = 'loading';
    this.error = null;
    try {
      const { data } = await getTranscriptApiV1AssetsAssetIdTranscriptGet({
        path: { asset_id: assetId },
      });
      if (token !== this.#token) return;
      this.segments = (data as TranscriptOut).segments ?? [];
      this.status = 'ready';
    } catch (cause) {
      if (token !== this.#token) return;
      this.segments = [];
      if (cause instanceof ApiError && cause.status === 404) this.status = 'missing';
      else {
        this.status = 'error';
        this.error = cause instanceof Error ? cause.message : 'The transcript could not be read.';
      }
    }
  }

  reset(): void {
    this.#token++;
    this.assetId = null;
    this.status = 'idle';
    this.segments = [];
    this.error = null;
  }
}

export const transcript = new TranscriptStore();
