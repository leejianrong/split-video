import { announce } from '../a11y/announce';
import {
  getVideoTimelineApiV1ProjectTimelineGet,
  postCondensedPlanApiV1AssetsAssetIdCondensedPlanPost,
  type CondensedPlanOut,
} from '../api/client';
import { project as defaultProject, toProjectError, type ProjectError } from './project.svelte';
import type { ProjectStore } from './project.svelte';

/** One span of the plan under review: a section the plan keeps, with the edges the user can change. */
export interface PlanSpan {
  id: string;
  title: string;
  /** Seconds of the recording. */
  start: number;
  end: number;
  included: boolean;
}

/**
 * The plan review (SPL-165): a list of spans an agent or the Highlights tab proposes to keep, checked against a target
 * length with a dry run of the condensed plan (`POST /assets/{id}/condensed-plan` with `video`) before anything is
 * written. Toggling a span or moving an edge asks the dry run again, so the totals are the engine's, never a sum made
 * here. Apply sends the same request with `apply` and the project's revision (`If-Match`): the video's own timeline
 * is replaced in one edit, so one undo puts it back.
 */
export class PlanReviewStore {
  assetId = $state<string | null>(null);
  spans = $state<PlanSpan[]>([]);
  targetSeconds = $state(60);
  cutDead = $state(true);
  report = $state<CondensedPlanOut | null>(null);
  /** Why the dry run or the apply was refused, with the fix; null after a good one. */
  error = $state<ProjectError | null>(null);
  loading = $state(false);
  applying = $state(false);

  included = $derived(this.spans.filter((s) => s.included));
  canApply = $derived(
    this.report !== null && this.included.length > 0 && !this.loading && !this.applying,
  );

  /** The numbers of the dry run, typed (the API schema leaves `target` and `totals` open). */
  summary = $derived(
    this.report === null
      ? null
      : {
          output: this.report.totals.output ?? 0,
          cut: this.report.totals.cut ?? 0,
          sections: this.report.spans.length,
          target: Number(this.report.target.seconds),
          difference: Number(this.report.target.difference),
          status: String(this.report.target.status),
        },
  );

  #ticket = 0;
  #project: ProjectStore;

  constructor(project: ProjectStore = defaultProject) {
    this.#project = project;
  }

  /** Start reviewing `spans` of the asset; the target defaults to what they add up to. */
  async open(assetId: string, spans: readonly Omit<PlanSpan, 'included'>[]): Promise<void> {
    this.assetId = assetId;
    this.spans = spans.map((s) => ({ ...s, included: true }));
    this.targetSeconds = Math.max(1, Math.round(spans.reduce((n, s) => n + s.end - s.start, 0)));
    this.report = null;
    this.error = null;
    await this.refresh();
  }

  #request(apply: boolean) {
    const id = this.#project.id;
    if (!this.assetId || id === null) return null;
    return {
      path: { asset_id: this.assetId },
      body: {
        video: id,
        keep: this.included.map((s) => ({ start: s.start, end: s.end })),
        target_seconds: this.targetSeconds,
        dead_mode: this.cutDead ? 'cut' : 'keep',
        apply,
      },
    };
  }

  /** Ask the dry run again (after a toggle or an edit); only the newest answer is shown. */
  async refresh(): Promise<void> {
    const ticket = ++this.#ticket;
    this.error = null;
    if (this.included.length === 0 || !(this.targetSeconds > 0)) {
      this.report = null;
      return;
    }
    const request = this.#request(false);
    if (!request) return;
    this.loading = true;
    try {
      const { data } = await postCondensedPlanApiV1AssetsAssetIdCondensedPlanPost(request);
      if (ticket === this.#ticket) this.report = data;
    } catch (cause) {
      if (ticket !== this.#ticket) return;
      this.report = null;
      this.error = toProjectError(cause);
    } finally {
      if (ticket === this.#ticket) this.loading = false;
    }
  }

  toggle(id: string): Promise<void> {
    const span = this.spans.find((s) => s.id === id);
    if (span) span.included = !span.included;
    return this.refresh();
  }

  /** Move the edges of one span (seconds of the recording). */
  edit(id: string, start: number, end: number): Promise<void> {
    const span = this.spans.find((s) => s.id === id);
    if (span && Number.isFinite(start) && Number.isFinite(end)) {
      span.start = start;
      span.end = end;
    }
    return this.refresh();
  }

  setTarget(seconds: number): Promise<void> {
    this.targetSeconds = seconds;
    return this.refresh();
  }

  setCutDead(on: boolean): Promise<void> {
    this.cutDead = on;
    return this.refresh();
  }

  /** Replace the video's timeline with the plan, based on the revision this page holds. Resolves with whether it applied. */
  async apply(): Promise<boolean> {
    const request = this.#request(true);
    const id = this.#project.id;
    if (!request || id === null || !this.canApply) return false;
    this.applying = true;
    this.error = null;
    const ok = await this.#project.edit(async (match) => {
      await postCondensedPlanApiV1AssetsAssetIdCondensedPlanPost({ ...request, ...match });
      const { data } = await getVideoTimelineApiV1ProjectTimelineGet({ query: { path: id } });
      return data;
    });
    this.applying = false;
    if (!ok) {
      this.error = this.#project.editError;
      return false;
    }
    announce(`Applied the plan: ${this.included.length} sections on the timeline`);
    return true;
  }
}

export const planReview = new PlanReviewStore();
