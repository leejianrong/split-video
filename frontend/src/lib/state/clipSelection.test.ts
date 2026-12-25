import { describe, expect, it } from 'vitest';
import { ClipSelectionStore } from './clipSelection.svelte';

describe('ClipSelectionStore', () => {
  it('picks one half of a clip and forgets it with the next selection', () => {
    const store = new ClipSelectionStore();
    store.selectHalf('c1', 'audio');
    expect([store.ids, store.half('c1'), store.half('c2')]).toEqual([['c1'], 'audio', null]);
    store.selectAll(['c1', 'c2']);
    expect(store.half('c1')).toBeNull();
    store.selectHalf('c1', 'video');
    store.ids = ['c1', 'c2']; // another selection set by hand: the half no longer applies
    expect(store.half('c1')).toBeNull();
  });

  it('toggles linked selection, on by default', () => {
    const store = new ClipSelectionStore();
    expect(store.linked).toBe(true);
    expect(store.toggleLinked()).toBe(false);
  });

  it('clears the halves with the selection', () => {
    const store = new ClipSelectionStore();
    store.selectHalf('c1', 'video');
    store.clear();
    expect(store.ids).toEqual([]);
    expect(store.halves).toEqual({});
  });
});
