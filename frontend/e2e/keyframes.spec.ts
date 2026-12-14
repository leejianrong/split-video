import type { Page } from '@playwright/test';
import { test, expect, openEditor, timeline, type App } from './fixtures';

// Keyframe controls (SPL-85): add keyframes at the playhead from the inspector, see them as diamonds on the clip, drag
// one in time, remove one; the engine stores them and the preview still renders.

interface Keyframed {
  id: string;
  start: number;
  keyframes?: Record<string, { at: number; value: number }[]>;
}

const pipKeyframes = async (app: App) => {
  const clips = (await timeline(app)).tracks.flatMap((t) => t.clips) as unknown as Keyframed[];
  return clips.find((c) => c.id === 'pip')?.keyframes?.x ?? [];
};

async function seek(page: Page, time: number) {
  const pps = Number(await page.getByTestId('timeline').getAttribute('data-px-per-second'));
  const ruler = (await page.getByTestId('ruler').boundingBox())!;
  const scroll = Number(await page.getByTestId('timeline').getAttribute('data-scroll-left'));
  await page.mouse.click(ruler.x + time * pps - scroll, ruler.y + ruler.height / 2);
}

test('keyframes: add at the playhead, drag a diamond, remove', async ({ page, app }) => {
  const main = (await timeline(app)).tracks[0]!.clips[0]!;
  app.applyOps([
    { op: 'add_track', id: 'ov', kind: 'video' },
    { op: 'add_clip', id: 'pip', track: 'ov', asset: main.asset, in: 0, out: 40, start: 10 },
  ]);
  await openEditor(page, app);
  const clip = page.locator('[data-clip-id="pip"]').first();
  await expect(clip).toBeVisible({ timeout: 20_000 });
  const frames: number[] = [];
  page.on('response', (r) => {
    if (r.url().includes('/project/preview-frame')) frames.push(r.status());
  });
  await clip.click();
  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Keyframes' }).click();
  await expect(page.getByTestId('keyframes-empty')).toBeVisible();

  await seek(page, 15);
  await page.getByTestId('keyframe-add').click();
  await expect.poll(async () => (await pipKeyframes(app)).length, { timeout: 15_000 }).toBe(1);
  expect((await pipKeyframes(app))[0]!.at).toBeCloseTo(5, 0);

  // A value the user types goes to the engine as a fraction.
  await page.getByLabel('Position X (%)').fill('20');
  await page.getByLabel('Position X (%)').press('Enter');
  await expect.poll(async () => (await pipKeyframes(app))[0]?.value).toBeCloseTo(0.2, 3);

  await seek(page, 30);
  await page.getByTestId('keyframe-add').click();
  await expect.poll(async () => (await pipKeyframes(app)).length, { timeout: 15_000 }).toBe(2);
  await expect(page.getByTestId('keyframe-diamond')).toHaveCount(2);

  // Drag the first diamond 5 s later.
  const pps = Number(await page.getByTestId('timeline').getAttribute('data-px-per-second'));
  const first = (await page.getByTestId('keyframe-diamond').first().boundingBox())!;
  const x = first.x + first.width / 2;
  const y = first.y + first.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 5 * pps, y, { steps: 8 });
  await page.mouse.up();
  await expect
    .poll(async () => (await pipKeyframes(app))[0]?.at, { timeout: 15_000 })
    .toBeCloseTo(10, 0);
  expect((await pipKeyframes(app))[0]!.value).toBeCloseTo(0.2, 3);

  // The preview renders the animated clip.
  await expect.poll(() => frames.filter((s) => s === 200).length).toBeGreaterThan(0);
  expect(frames.filter((s) => s >= 400)).toEqual([]);

  await page.getByRole('button', { name: 'Remove keyframe' }).first().click();
  await expect.poll(async () => (await pipKeyframes(app)).length, { timeout: 15_000 }).toBe(1);
  await page.getByTestId('keyframe-clear').click();
  await expect.poll(async () => (await pipKeyframes(app)).length, { timeout: 15_000 }).toBe(0);
  await expect(page.getByTestId('keyframe-diamond')).toHaveCount(0);
});
