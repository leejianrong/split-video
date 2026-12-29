import { beforeEach, describe, expect, it, vi } from 'vitest';

const list = vi.fn();
const restore = vi.fn();
const purge = vi.fn();
const delAsset = vi.fn();
vi.mock('../api/generated/sdk.gen', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api/generated/sdk.gen')>()),
  listTrashApiV1TrashGet: (...a: unknown[]) => list(...a),
  restoreItemApiV1TrashItemIdRestorePost: (...a: unknown[]) => restore(...a),
  purgeItemApiV1TrashItemIdDelete: (...a: unknown[]) => purge(...a),
  deleteAssetApiV1AssetsAssetIdDelete: (...a: unknown[]) => delAsset(...a),
  listAssetsApiV1AssetsGet: () => Promise.resolve({ data: { assets: [] } }),
}));

import { ApiError, type TrashItemOut } from '../api/client';
import { TrashStore } from './trash.svelte';
import { ToastStore } from './toasts.svelte';

const item = (over: Partial<TrashItemOut> = {}): TrashItemOut => ({
  id: 't_1',
  kind: 'project',
  name: 'reel',
  deleted_at: 1,
  expires_at: 2,
  size: 0,
  ...over,
});

describe('TrashStore', () => {
  let toasts: ToastStore;
  let store: TrashStore;
  beforeEach(() => {
    vi.resetAllMocks();
    toasts = new ToastStore();
    store = new TrashStore(toasts);
  });

  it('loads the items and the retention', async () => {
    list.mockResolvedValue({ data: { items: [item()], retention_days: 7 } });
    await store.load();
    expect(store.status).toBe('ready');
    expect(store.items.map((i) => i.id)).toEqual(['t_1']);
  });

  it('says what went wrong when loading fails', async () => {
    list.mockRejectedValue(
      new ApiError({ status: 501, code: 'trash.unsupported_backend', message: 'No trash.' }),
    );
    await store.load();
    expect(store.status).toBe('error');
    expect(store.error?.message).toContain('No trash');
  });

  it('restores an item and drops it from the list', async () => {
    store.items = [item(), item({ id: 't_2' })];
    restore.mockResolvedValue({ data: {} });
    expect(await store.restore(item())).toBe(true);
    expect(store.items.map((i) => i.id)).toEqual(['t_2']);
    expect(toasts.items.at(-1)?.message).toBe('Restored reel.');
  });

  it('keeps the item and shows an error toast when restore is refused', async () => {
    store.items = [item()];
    restore.mockRejectedValue(
      new ApiError({ status: 409, code: 'trash.name_taken', message: 'Name taken.' }),
    );
    expect(await store.restore(item())).toBe(false);
    expect(store.items).toHaveLength(1);
    expect(toasts.items.at(-1)?.kind).toBe('error');
  });

  it('empties an item for good', async () => {
    store.items = [item()];
    purge.mockResolvedValue({ data: {} });
    expect(await store.empty(item())).toBe(true);
    expect(store.items).toEqual([]);
  });

  it('deleting an asset offers an Undo that restores it', async () => {
    delAsset.mockResolvedValue({ data: item({ id: 't_9', kind: 'asset', name: 'gig.mp4' }) });
    restore.mockResolvedValue({ data: {} });
    expect(await store.deleteAsset('a_1', 'gig.mp4')).toBe(true);
    const toast = toasts.items.at(-1);
    expect(toast?.message).toContain('gig.mp4');
    expect(toast?.action?.label).toBe('Undo');
    toast?.action?.onclick();
    await vi.waitFor(() => expect(restore).toHaveBeenCalledWith({ path: { item_id: 't_9' } }));
  });
});
