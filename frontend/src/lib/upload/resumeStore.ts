import type { ResumeStore } from './resumableUpload';

const KEY = 'split-video.uploads.v1';

interface Entry {
  uploadId: string;
  name: string;
  size: number;
  at: number;
}

/** A file that was being sent when the page went away: choosing it again continues the upload. */
export interface Pending {
  key: string;
  name: string;
  size: number;
}

/**
 * Remembers open uploads in `localStorage` (try/catch: uploads work without it, they just cannot resume after a
 * reload). It holds an upload id and a file name, never the file or a credential. Entries older than the server's
 * 24 hour lifecycle rule are dropped.
 */
export function localResumeStore(
  storage: Pick<Storage, 'getItem' | 'setItem'> | null = safeStorage(),
  now: () => number = Date.now,
): ResumeStore & { pending(): Pending[] } {
  const read = (): Record<string, Entry> => {
    try {
      const parsed: unknown = JSON.parse(storage?.getItem(KEY) ?? '{}');
      const fresh: Record<string, Entry> = {};
      if (typeof parsed === 'object' && parsed !== null) {
        for (const [key, value] of Object.entries(parsed)) {
          const e = value as Partial<Entry>;
          if (
            typeof e.uploadId === 'string' &&
            typeof e.at === 'number' &&
            now() - e.at < 24 * 3600_000
          ) {
            fresh[key] = {
              uploadId: e.uploadId,
              name: String(e.name),
              size: Number(e.size),
              at: e.at,
            };
          }
        }
      }
      return fresh;
    } catch {
      return {};
    }
  };
  const write = (entries: Record<string, Entry>) => {
    try {
      storage?.setItem(KEY, JSON.stringify(entries));
    } catch {
      // a full or blocked store: resume after a reload is lost, nothing else
    }
  };
  return {
    get: (key) => read()[key]?.uploadId ?? null,
    set(key, entry) {
      write({ ...read(), [key]: { ...entry, at: now() } });
    },
    delete(key) {
      const entries = read();
      delete entries[key];
      write(entries);
    },
    pending: () => Object.entries(read()).map(([key, e]) => ({ key, name: e.name, size: e.size })),
  };
}

function safeStorage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    return null;
  }
}
