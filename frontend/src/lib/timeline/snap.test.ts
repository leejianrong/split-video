import { describe, expect, it } from 'vitest';
import { snapEdges } from './snap';

describe('snapEdges', () => {
  it('pulls the nearest edge onto the nearest point within the tolerance', () => {
    const snap = snapEdges([10, 20], [10.3, 25], 0.5);
    expect(snap?.delta).toBeCloseTo(0.3);
    expect(snap?.point).toBe(10.3);
    expect(snapEdges([10, 20], [19.8, 10.4], 0.5)?.point).toBe(19.8);
  });
  it('does nothing outside the tolerance or without points', () => {
    expect(snapEdges([10], [11], 0.5)).toBeNull();
    expect(snapEdges([10], [], 0.5)).toBeNull();
  });
});
