import type { Page } from '@playwright/test';
import { test, expect, openEditor, timeline, type App } from './fixtures';

// Multi-select (SPL-80): Shift-click adds clips, dragging one moves them all by the same amount, Ctrl+C / Ctrl+V pastes
// the copies at the playhead, and the engine's overlap rule decides what a paste may do.

async function scene(app: App) {
  const main = (await timeline(app)).tracks[0]!.clips[0]!;
  app.applyOps([
    { op: 'add_track', id: 'ov1', kind: 'video' },
    { op: 'add_track', id: 'ov2', kind: 'video' },
    { op: 'add_clip', id: 'p1', track: 'ov1', asset: main.asset, in: 0, out: 10, start: 20 },
    { op: 'add_clip', id: 'p2', track: 'ov2', asset: main.asset, in: 0, out: 10, start: 50 },
  ]);
}

const startOf = async (app: App, id: string) =>
  (await timeline(app)).tracks.flatMap((t) => t.clips).find((c) => c.id === id)?.start;
const clip = (page: Page, id: string) => page.locator(`[data-clip-id="${id}"]`).first();

async function setup(page: Page, app: App) {
  await scene(app);
  await openEditor(page, app);
  await expect(clip(page, 'p2')).toBeVisible({ timeout: 20_000 });
  await page.keyboard.press('n'); // snapping off: the drag distance is exact
  await clip(page, 'p1').click();
  await clip(page, 'p2').click({ modifiers: ['Shift'] });
  await expect(page.locator('[data-testid=clip][aria-selected=true]')).toHaveCount(2);
}

test('dragging one selected clip moves all of them by the same time', async ({ page, app }) => {
  await setup(page, app);
  const pps = Number(await page.getByTestId('timeline').getAttribute('data-px-per-second'));
  const box = (await clip(page, 'p1').boundingBox())!;
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 5 * pps, y, { steps: 8 });
  await page.mouse.up();
  await expect.poll(() => startOf(app, 'p1')).toBeCloseTo(25, 0);
  const p1 = (await startOf(app, 'p1'))!;
  expect((await startOf(app, 'p2'))! - p1).toBeCloseTo(30, 3);
});

test('Ctrl+C then Ctrl+V pastes the selection at the playhead, keeping the distance', async ({
  page,
  app,
}) => {
  await setup(page, app);
  await page.keyboard.press('Control+c');
  const ruler = (await page.getByTestId('ruler').boundingBox())!;
  await page.mouse.click(ruler.x + ruler.width * 0.8, ruler.y + ruler.height / 2);
  const at = Number(await page.getByTestId('playhead').getAttribute('data-time'));
  await page.keyboard.press('Control+v');
  await expect
    .poll(async () => (await timeline(app)).tracks.flatMap((t) => t.clips).length)
    .toBe(5);
  const clips = (await timeline(app)).tracks.flatMap((t) => t.clips);
  const copies = clips.filter((c) => c.id !== 'p1' && c.id !== 'p2' && c.start > 15);
  const starts = copies.map((c) => c.start).sort((a, b) => a - b);
  expect(starts[0]).toBeCloseTo(at, 1);
  expect(starts[1]! - starts[0]!).toBeCloseTo(30, 3);
  await expect(page.locator('[data-testid=clip][aria-selected=true]')).toHaveCount(2);
});

test('pasting onto an existing clip is refused by the engine and changes nothing', async ({
  page,
  app,
}) => {
  await setup(page, app);
  await page.keyboard.press('Control+c');
  const before = (await timeline(app)).revision;
  // The playhead sits inside p1's own span, so the copy of p1 would overlap it.
  const box = (await clip(page, 'p1').boundingBox())!;
  const ruler = (await page.getByTestId('ruler').boundingBox())!;
  await page.mouse.click(box.x + box.width / 2, ruler.y + ruler.height / 2);
  await page.keyboard.press('Control+v');
  await expect(page.locator('[data-kind=error]').first()).toBeVisible();
  expect((await timeline(app)).revision).toBe(before);
});
