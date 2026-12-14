import { listCaptionStylesApiV1CaptionStylesGet, type CaptionStylesOut } from '../api/client';

export type CaptionStyleInfo = CaptionStylesOut['styles'][number];

/** What an export burns in: the style's name and, when the user changed them, the position and size. */
export interface CaptionLook {
  style: string;
  /** '' keeps the style's own position. */
  position: string;
  /** A fraction of the frame height, or null for the style's own. */
  size: number | null;
}

export const CAPTIONS_KEY = 'split-video.captions.v1';
/** The look exports used before there was a choice. */
export const DEFAULT_LOOK: Readonly<CaptionLook> = { style: 'shorts', position: '', size: null };

type StoreLike = Pick<Storage, 'getItem' | 'setItem'>;

function safeStorage(): StoreLike | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}

function load(storage: StoreLike | null): CaptionLook {
  try {
    const raw = storage?.getItem(CAPTIONS_KEY);
    if (!raw) return { ...DEFAULT_LOOK };
    const d = JSON.parse(raw) as Partial<CaptionLook>;
    return {
      style: typeof d.style === 'string' && d.style ? d.style : DEFAULT_LOOK.style,
      position: typeof d.position === 'string' ? d.position : '',
      size: typeof d.size === 'number' && Number.isFinite(d.size) ? d.size : null,
    };
  } catch {
    return { ...DEFAULT_LOOK };
  }
}

/**
 * The caption look (ux-spec #left-tabs, Captions): which of the engine's styles to burn in, and an optional position
 * and size. The styles are the engine's (`GET /caption-styles`); the choice is a per-browser preference like the layout,
 * and the export sends it as `captions`, `caption_position` and `caption_font_size`.
 */
export class CaptionsStore {
  styles = $state<CaptionStyleInfo[]>([]);
  positions = $state<string[]>([]);
  sizeRange = $state<[number, number]>([0.01, 0.2]);
  status = $state<'idle' | 'loading' | 'ready' | 'error'>('idle');
  look = $state<CaptionLook>({ ...DEFAULT_LOOK });
  #storage: StoreLike | null;

  constructor(storage: StoreLike | null = safeStorage()) {
    this.#storage = storage;
    this.look = load(storage);
  }

  current = $derived(this.styles.find((s) => s.name === this.look.style) ?? null);

  async ensureLoaded(): Promise<void> {
    if (this.status === 'loading' || this.status === 'ready') return;
    this.status = 'loading';
    try {
      const { data } = await listCaptionStylesApiV1CaptionStylesGet();
      this.styles = data.styles;
      this.positions = data.positions;
      this.sizeRange = [data.font_size_range[0] ?? 0.01, data.font_size_range[1] ?? 0.2];
      // A remembered style the engine no longer has falls back to the default look.
      if (!data.styles.some((s) => s.name === this.look.style))
        this.set({ style: data.default_style });
      this.status = 'ready';
    } catch {
      this.status = 'error';
    }
  }

  /** Change part of the look and remember it. Picking another style clears the position and size, which were made for the old one. */
  set(change: Partial<CaptionLook>): void {
    const restyle = change.style !== undefined && change.style !== this.look.style;
    this.look = {
      ...this.look,
      ...(restyle ? { position: '', size: null } : {}),
      ...change,
    };
    try {
      this.#storage?.setItem(CAPTIONS_KEY, JSON.stringify(this.look));
    } catch {
      // Blocked site data: the choice still applies to this session.
    }
  }
}

export const captions = new CaptionsStore();
