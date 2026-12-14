import { describe, expect, it } from 'vitest';
import { filterSegments, wordIndexAt } from './transcriptWords';

const words = [{ start: 0 }, { start: 1 }, { start: 2.5 }];

describe('wordIndexAt', () => {
  it('finds the last word that started', () => {
    expect(wordIndexAt(words, -1)).toBe(-1);
    expect(wordIndexAt(words, 0)).toBe(0);
    expect(wordIndexAt(words, 2.4)).toBe(1);
    expect(wordIndexAt(words, 99)).toBe(2);
    expect(wordIndexAt([], 1)).toBe(-1);
  });
});

describe('filterSegments', () => {
  const seg = (text: string) => ({ start: 0, end: 1, text, words: [] });
  it('keeps matches, ignoring case, and everything for a blank query', () => {
    const all = [seg('Hello world'), seg('goodbye')];
    expect(filterSegments(all, 'WORLD')).toEqual([all[0]]);
    expect(filterSegments(all, '  ')).toHaveLength(2);
  });
});
