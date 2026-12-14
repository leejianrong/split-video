import { beforeEach, describe, expect, it, vi } from 'vitest';

const plan = vi.fn();
const timeline = vi.fn();
vi.mock('../api/generated/sdk.gen', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api/generated/sdk.gen')>()),
  postCondensedPlanApiV1AssetsAssetIdCondensedPlanPost: (...a: unknown[]) => plan(...a),
  getVideoTimelineApiV1ProjectTimelineGet: (...a: unknown[]) => timeline(...a),
}));

import { PlanReviewStore } from './planReview.svelte';
import { ProjectStore } from './project.svelte';

const report = (output: number, count: number) => ({
  data: {
    target: { seconds: 60, status: 'on_target', difference: 0 },
    totals: { output, cut: 600 - output },
    spans: Array.from({ length: count }, () => ({})),
    warnings: [],
  },
});

function setup() {
  const project = new ProjectStore();
  project.id = 'gig.mp4';
  project.timeline = { revision: 4, tracks: [] } as never;
  return { project, store: new PlanReviewStore(project) };
}

const spans = [
  { id: 'a', title: 'One', start: 10, end: 40 },
  { id: 'b', title: 'Two', start: 100, end: 130 },
];

describe('PlanReviewStore', () => {
  beforeEach(() => {
    plan.mockReset();
    timeline.mockReset();
  });

  it('loads from a dry run against the open video and defaults the target to the spans', async () => {
    plan.mockResolvedValue(report(60, 2));
    const { store } = setup();
    await store.open('a_1', spans);
    const call = plan.mock.calls[0]![0];
    expect(call.path).toEqual({ asset_id: 'a_1' });
    expect(call.body).toMatchObject({ video: 'gig.mp4', target_seconds: 60, apply: false });
    expect(call.body.keep).toEqual([
      { start: 10, end: 40 },
      { start: 100, end: 130 },
    ]);
    expect(store.report?.totals.output).toBe(60);
  });

  it('toggling a span asks the dry run again without it', async () => {
    plan.mockResolvedValueOnce(report(60, 2)).mockResolvedValueOnce(report(30, 1));
    const { store } = setup();
    await store.open('a_1', spans);
    await store.toggle('b');
    expect(plan.mock.calls[1]![0].body.keep).toEqual([{ start: 10, end: 40 }]);
    expect(store.report?.totals.output).toBe(30);
  });

  it('applies with the project revision, once, and reads the timeline again', async () => {
    plan.mockResolvedValue(report(60, 2));
    timeline.mockResolvedValue({ data: { revision: 5, tracks: [] } });
    const { store, project } = setup();
    await store.open('a_1', spans);
    expect(await store.apply()).toBe(true);
    const applied = plan.mock.calls.at(-1)![0];
    expect(applied.body.apply).toBe(true);
    expect(applied.headers['If-Match']).toBe('"4"');
    expect(project.timeline?.revision).toBe(5);
  });

  it('cannot apply with every span cut', async () => {
    plan.mockResolvedValue(report(60, 2));
    const { store } = setup();
    await store.open('a_1', spans);
    await store.toggle('a');
    await store.toggle('b');
    expect(store.report).toBeNull();
    expect(store.canApply).toBe(false);
  });
});
