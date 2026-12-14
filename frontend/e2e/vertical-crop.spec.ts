import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, openEditor, timeline } from './fixtures';

// Vertical crop preview and vertical renders (SPL-113): the preview follows the export's fit, "Preview the vertical
// crop" puts the canvas at 9:16 with Crop to fill, and a short is queued as a vertical file with captions asked for.

test('the preview asks for the export fit and the vertical crop, and a short renders vertical', async ({
  page,
  app,
}) => {
  const asked: string[] = [];
  page.on('request', (r) => {
    if (r.url().includes('/project/preview-frame')) asked.push(r.url());
  });
  await openEditor(page, app);
  const main = (await timeline(app)).tracks[0]!.clips[0]!;
  // A short is a labelled clip on the main track (the Highlights tab makes them): a 3 s one keeps the render small.
  app.applyOps([
    { op: 'add_clip', id: 'short1', asset: main.asset, in: 10, out: 13, label: 'Short: demo' },
  ]);
  await expect(page.locator('[data-clip-id="short1"]').first()).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('preview-still')).toBeVisible();

  // The header's fit is the export's: the next still asks for it.
  await page.getByTestId('preview-fit').selectOption('crop');
  await expect
    .poll(() => asked.some((u) => u.includes('fit=crop')), { timeout: 20_000 })
    .toBe(true);

  // Shorts mode: one click shows the vertical crop in the preview.
  await page.getByTestId('export-button').click();
  const dialog = page.locator('dialog[open]');
  await dialog.getByLabel('Each highlight as a short').check();
  await dialog.getByTestId('preview-vertical').click();
  await expect(page.getByTestId('ratio')).toHaveValue('9:16');
  await expect
    .poll(() => asked.some((u) => u.includes('preset=vertical-1080') && u.includes('fit=crop')), {
      timeout: 20_000,
    })
    .toBe(true);
  await expect(dialog.getByTestId('preview-vertical')).toBeDisabled();

  // Queue it with captions asked for; the file is vertical.
  await dialog.getByTestId('export-captions').check();
  await page.fill('[data-testid=export-folder]', 'shorts');
  await page.getByTestId('start-export').click();
  const row = page.getByTestId('queue-row').first();
  await expect(row).toHaveAttribute('data-state', 'done', { timeout: 120_000 });
  const files = fs.readdirSync(path.join(app.dir, 'shorts'));
  expect(files).toHaveLength(1);
  const probe = execFileSync(
    'ffprobe',
    [
      '-v',
      'error',
      '-show_entries',
      'stream=width,height',
      '-of',
      'json',
      path.join(app.dir, 'shorts', files[0]!),
    ],
    { timeout: 30_000 },
  ).toString();
  const video = (
    JSON.parse(probe) as { streams: { width?: number; height?: number }[] }
  ).streams.find((s) => s.height)!;
  expect([video.width, video.height]).toEqual([1080, 1920]);
});
