import { beforeEach, describe, expect, it, vi } from 'vitest';

const analyze = vi.fn();
const classify = vi.fn();
const rethreshold = vi.fn();
vi.mock('../api/generated/sdk.gen', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api/generated/sdk.gen')>()),
  analyzeApiV1AnalyzePost: (...args: unknown[]) => analyze(...args),
  classificationApiV1ClassificationGet: (...args: unknown[]) => classify(...args),
  rethresholdClassificationApiV1ClassificationThresholdsPost: (...args: unknown[]) =>
    rethreshold(...args),
}));

import { ClassificationStore } from './classification.svelte';
import { JobsStore, type Job } from './jobs.svelte';

const response = (analyzed: boolean, thresholds = { music: 0.3 }) => ({
  data: {
    analyzed,
    thresholds,
    regions: analyzed
      ? [{ start: 0, end: 5, bucket: 'music', score: 0.9, secondary: null, scores: {} }]
      : [],
    lanes: {},
  },
});
const job = (state: string, extra: Partial<Job> = {}) =>
  ({ id: 'j1', kind: 'analysis', state, total: 100, fraction: 0.4, ...extra }) as unknown as Job;

beforeEach(() => {
  analyze.mockReset();
  classify.mockReset();
  rethreshold.mockReset();
});

describe('ClassificationStore', () => {
  it('reads the bands a recording already has', async () => {
    classify.mockResolvedValue(response(true));
    const store = new ClassificationStore(new JobsStore(() => () => undefined));
    await store.load('gig.mp4');
    expect(store.analyzed).toBe(true);
    expect(store.regions).toHaveLength(1);
  });

  it('runs the analysis job, then reads the bands when it finishes', async () => {
    classify.mockResolvedValue(response(false));
    analyze.mockResolvedValue({ data: { job_id: 'j1' } });
    const jobs = new JobsStore(() => () => undefined);
    const store = new ClassificationStore(jobs);
    await store.load('gig.mp4');
    expect(store.analyzed).toBe(false);

    await store.analyze();
    expect(store.state).toBe('running');
    jobs.ingest(job('running'));
    expect(store.fraction).toBe(0.4);

    classify.mockResolvedValue(response(true));
    jobs.ingest(job('done', { fraction: 1 }));
    await vi.waitFor(() => expect(store.analyzed).toBe(true));
    expect(store.state).toBe('idle');
  });

  it('shows a failed job as an error', async () => {
    classify.mockResolvedValue(response(false));
    analyze.mockResolvedValue({ data: { job_id: 'j1' } });
    const jobs = new JobsStore(() => () => undefined);
    const store = new ClassificationStore(jobs);
    await store.load('gig.mp4');
    await store.analyze();
    jobs.ingest(job('error', { error: 'model missing' }));
    await vi.waitFor(() => expect(store.state).toBe('error'));
    expect(store.error?.message).toContain('model missing');
  });

  it('re-thresholds through the server without starting a job', async () => {
    classify.mockResolvedValue(response(true));
    rethreshold.mockResolvedValue(response(true, { music: 0.6 }));
    const store = new ClassificationStore(new JobsStore(() => () => undefined));
    await store.load('gig.mp4');
    await store.setThresholds({ music: 0.6 });
    expect(rethreshold).toHaveBeenCalledWith({
      query: { path: 'gig.mp4' },
      body: { thresholds: { music: 0.6 } },
    });
    expect(store.thresholds.music).toBe(0.6);
    expect(analyze).not.toHaveBeenCalled();
  });
});
