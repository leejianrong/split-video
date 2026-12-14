import { test, expect, openEditor, timeline } from './fixtures';

// Snapping (SPL-78): a trimmed edge within 8 px of another clip's edge lands on it exactly, with a guide line; N turns
// it off, and Alt held for one drag does the same for that drag.

async function setup(page: import('@playwright/test').Page, app: import('./fixtures').App) {
  await openEditor(page, app);
  const main = (await timeline(app)).tracks[0]!.clips[0]!;
  app.applyOps([
    { op: 'add_track', id: 'ov', kind: 'video' },
    { op: 'add_track', id: 'ov2', kind: 'video' },
    { op: 'add_clip', id: 'pip', track: 'ov', asset: main.asset, in: 0, out: 20, start: 25 },
    { op: 'add_clip', id: 'other', track: 'ov2', asset: main.asset, in: 0, out: 20, start: 60 },
  ]);
  await expect(page.locator('[data-clip-id="other"]').first()).toBeVisible({ timeout: 20_000 });
}

const endOf = async (app: import('./fixtures').App) =>
  (await timeline(app)).tracks.flatMap((t) => t.clips).find((c) => c.id === 'pip')!.end;

/** Drag the end handle of `pip` so its edge is about 4 px short of second 60, the start of `other`. */
async function dragEnd(page: import('@playwright/test').Page, alt: boolean) {
  const pps = Number(await page.getByTestId('timeline').getAttribute('data-px-per-second'));
  const handle = page.locator('[data-clip-id="pip"]').first().getByTestId('trim-end');
  const box = (await handle.boundingBox())!;
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  await page.mouse.move(x, y);
  if (alt) await page.keyboard.down('Alt');
  await page.mouse.down();
  await page.mouse.move(x + (15 * pps - 4), y, { steps: 8 });
  const guide = page.getByTestId('snap-guide');
  const guideShown = await guide.isVisible();
  await page.mouse.up();
  if (alt) await page.keyboard.up('Alt');
  return guideShown;
}

test('snapping: a trimmed edge snaps to the next clip edge and shows the guide', async ({
  page,
  app,
}) => {
  await setup(page, app);
  await expect(page.getByTestId('snapping-status')).toHaveText('Snapping on');
  expect(await dragEnd(page, false)).toBe(true);
  await expect.poll(() => endOf(app)).toBe(60);
});

test('snapping: Alt held for a drag skips it', async ({ page, app }) => {
  await setup(page, app);
  expect(await dragEnd(page, true)).toBe(false);
  await expect.poll(() => endOf(app)).not.toBe(45);
  expect(await endOf(app)).not.toBe(60);
});

test('snapping: N toggles it off and the drag no longer snaps', async ({ page, app }) => {
  await setup(page, app);
  await page.keyboard.press('n');
  await expect(page.getByTestId('snapping-status')).toHaveText('Snapping off');
  await expect(page.getByTestId('snapping-toggle')).toHaveAttribute('aria-pressed', 'false');
  expect(await dragEnd(page, false)).toBe(false);
  await expect.poll(() => endOf(app)).not.toBe(45);
  expect(await endOf(app)).not.toBe(60);
  await page.getByTestId('snapping-toggle').click();
  await expect(page.getByTestId('snapping-status')).toHaveText('Snapping on');
});
