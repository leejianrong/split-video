import {
  analyzeApiV1AnalyzePost,
  classificationApiV1ClassificationGet,
  rethresholdClassificationApiV1ClassificationThresholdsPost,
  type ClassificationResponse,
} from '../api/client';
import { jobs as defaultJobs, type Job, type JobsStore } from './jobs.svelte';
import { jobError } from './quickActions.svelte';
import { toProjectError, type ProjectError } from './project.svelte';

export type AnalyzeState = 'idle' | 'starting' | 'running' | 'error';

/**
 * The audio classes of the open recording (ux-spec #timeline): coloured bands on the audio lane. Analyze audio is the
 * existing analysis job (progress, real cancel); the bands are read from `GET /classification`, and changing a
 * threshold re-derives them on the server from the stored scores, without running the model again.
 */
export class ClassificationStore {
  projectId = $state<string | null>(null);
  data = $state<ClassificationResponse | null>(null);
  state = $state<AnalyzeState>('idle');
  jobId = $state<string | null>(null);
  error = $state<ProjectError | null>(null);

  #jobs: JobsStore;
  #token = 0;

  constructor(jobs: JobsStore = defaultJobs) {
    this.#jobs = jobs;
    jobs.onFinished((job) => void this.#finished(job));
  }

  analyzed = $derived(this.data?.analyzed === true);
  regions = $derived(this.data?.analyzed ? this.data.regions : []);
  thresholds = $derived(this.data?.thresholds ?? {});

  /** The running job's progress, 0 to 1, or null when unknown. */
  get job(): Job | null {
    return this.jobId ? (this.#jobs.byId[this.jobId] ?? null) : null;
  }
  get fraction(): number | null {
    const job = this.job;
    return job && job.total > 0 ? Math.min(1, job.fraction) : null;
  }

  /** Read what the server holds for the project (a project analysed earlier shows its bands at once). */
  async load(projectId: string): Promise<void> {
    const token = ++this.#token;
    this.projectId = projectId;
    try {
      const { data } = await classificationApiV1ClassificationGet({ query: { path: projectId } });
      if (token === this.#token) this.data = data;
    } catch {
      if (token === this.#token) this.data = null;
    }
  }

  async analyze(): Promise<void> {
    const id = this.projectId;
    if (!id || this.state === 'starting' || this.state === 'running') return;
    this.state = 'starting';
    this.error = null;
    try {
      const { data } = await analyzeApiV1AnalyzePost({ query: { path: id } });
      this.jobId = data.job_id;
      this.state = 'running';
      this.#jobs.watch(data.job_id);
      await this.#jobs.refresh(data.job_id);
    } catch (cause) {
      this.error = toProjectError(cause);
      this.state = 'error';
    }
  }

  async cancel(): Promise<void> {
    if (!this.jobId) return;
    try {
      await this.#jobs.cancel(this.jobId);
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }

  /** Set the thresholds (class to 0..1); the server derives the bands again from the stored scores. */
  async setThresholds(thresholds: Record<string, number>): Promise<void> {
    const id = this.projectId;
    if (!id) return;
    const token = ++this.#token;
    try {
      const { data } = await rethresholdClassificationApiV1ClassificationThresholdsPost({
        query: { path: id },
        body: { thresholds },
      });
      if (token === this.#token) this.data = data;
    } catch (cause) {
      this.error = toProjectError(cause);
    }
  }

  async #finished(job: Job): Promise<void> {
    if (job.id !== this.jobId) return;
    if (job.state === 'error') {
      this.error = jobError(job);
      this.state = 'error';
      return;
    }
    this.state = 'idle';
    if (job.state === 'done' && this.projectId) await this.load(this.projectId);
  }

  reset(): void {
    this.#token++;
    this.projectId = null;
    this.data = null;
    this.state = 'idle';
    this.jobId = null;
    this.error = null;
  }
}

export const classification = new ClassificationStore();
