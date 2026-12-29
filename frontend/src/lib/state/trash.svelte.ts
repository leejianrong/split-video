import {
  deleteAssetApiV1AssetsAssetIdDelete,
  listTrashApiV1TrashGet,
  purgeItemApiV1TrashItemIdDelete,
  restoreItemApiV1TrashItemIdRestorePost,
  type TrashItemOut,
} from '../api/client';
import { announce } from '../a11y/announce';
import { assets } from './assets.svelte';
import { toProjectError, type ProjectError } from './project.svelte';
import { toasts as defaultToasts, type ToastStore } from './toasts.svelte';

/** What the owner deleted in the last 7 days (docs/hosted/trash.md). Hosted deployments only; local files have no trash. */
export class TrashStore {
  items = $state<TrashItemOut[]>([]);
  retentionDays = $state(7);
  status = $state<'idle' | 'loading' | 'ready' | 'error'>('idle');
  error = $state<ProjectError | null>(null);
  #toasts: ToastStore;

  constructor(toasts: ToastStore = defaultToasts) {
    this.#toasts = toasts;
  }

  async load(): Promise<void> {
    this.status = 'loading';
    this.error = null;
    try {
      const { data } = await listTrashApiV1TrashGet();
      this.items = data.items;
      this.retentionDays = data.retention_days;
      this.status = 'ready';
    } catch (cause) {
      this.error = toProjectError(cause);
      this.status = 'error';
    }
  }

  /** Put an item back. The toast says what happened or what to try. */
  async restore(item: TrashItemOut): Promise<boolean> {
    try {
      await restoreItemApiV1TrashItemIdRestorePost({ path: { item_id: item.id } });
    } catch (cause) {
      const error = toProjectError(cause);
      this.#toasts.error(
        `Could not restore ${item.name}. ${error.message} ${error.fix ?? ''}`.trim(),
      );
      return false;
    }
    this.items = this.items.filter((i) => i.id !== item.id);
    if (item.kind === 'asset') await assets.load();
    announce(`Restored ${item.name}`);
    this.#toasts.show({ kind: 'success', message: `Restored ${item.name}.` });
    return true;
  }

  /** Delete one item for good now. */
  async empty(item: TrashItemOut): Promise<boolean> {
    try {
      await purgeItemApiV1TrashItemIdDelete({ path: { item_id: item.id } });
    } catch (cause) {
      const error = toProjectError(cause);
      this.#toasts.error(
        `Could not empty ${item.name}. ${error.message} ${error.fix ?? ''}`.trim(),
      );
      return false;
    }
    this.items = this.items.filter((i) => i.id !== item.id);
    announce(`Deleted ${item.name} for good`);
    return true;
  }

  /** Move a library file to the trash, with an Undo that restores it. */
  async deleteAsset(id: string, name: string): Promise<boolean> {
    let item: TrashItemOut;
    try {
      ({ data: item } = await deleteAssetApiV1AssetsAssetIdDelete({ path: { asset_id: id } }));
    } catch (cause) {
      const error = toProjectError(cause);
      this.#toasts.error(`Could not delete ${name}. ${error.message} ${error.fix ?? ''}`.trim());
      return false;
    }
    assets.items = assets.items.filter((a) => a.id !== id);
    this.#toasts.show({
      kind: 'info',
      message: `Deleted ${name}. It stays in the trash for ${this.retentionDays} days.`,
      duration: 10000,
      action: { label: 'Undo', onclick: () => void this.restore(item) },
    });
    announce(`Deleted ${name}`);
    return true;
  }
}

export const trash = new TrashStore();
