import { describe, expect, it } from 'vitest';
import { CAPTIONS_KEY, CaptionsStore } from './captions.svelte';

const memory = () => {
  const data = new Map<string, string>();
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
  };
};

describe('CaptionsStore', () => {
  it('starts on the look exports always had', () => {
    expect(new CaptionsStore(memory()).look).toEqual({ style: 'shorts', position: '', size: null });
  });

  it('remembers the style, position and size across sessions', () => {
    const storage = memory();
    const store = new CaptionsStore(storage);
    store.set({ style: 'minimal' });
    store.set({ position: 'top', size: 0.05 });
    expect(new CaptionsStore(storage).look).toEqual({
      style: 'minimal',
      position: 'top',
      size: 0.05,
    });
  });

  it('picking another style drops the position and size made for the old one', () => {
    const store = new CaptionsStore(memory());
    store.set({ position: 'top', size: 0.05 });
    store.set({ style: 'classic' });
    expect(store.look).toEqual({ style: 'classic', position: '', size: null });
  });

  it('ignores a damaged stored value', () => {
    const storage = memory();
    storage.setItem(CAPTIONS_KEY, '{nope');
    expect(new CaptionsStore(storage).look.style).toBe('shorts');
  });
});
