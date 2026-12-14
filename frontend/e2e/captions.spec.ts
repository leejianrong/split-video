import { test, expect, openEditor, timeline } from './fixtures';

// Caption styles (SPL-88): pick one in the Captions tab, it survives a reload, and the export burns it in.
test('captions: the chosen style persists and is the one the export renders with', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  const clip = (await timeline(app)).tracks[0]!.clips[0]!;
  app.applyOps([{ op: 'trim_clip', clip: clip.id, in: 0, out: 6 }]); // keep the render small
  await expect(page.locator(`[data-clip-id="${clip.id}"]`).first()).toHaveAttribute(
    'data-end',
    '6',
  );

  await page.getByRole('tab', { name: 'Captions' }).click();
  const styles = page.getByTestId('caption-style');
  await expect(styles).toHaveCount(3);
  await page.locator('[data-style=minimal]').click();
  await expect(page.locator('[data-style=minimal]')).toHaveAttribute('aria-checked', 'true');
  await page.selectOption('[data-testid=caption-position]', 'top');

  await page.reload();
  await page.getByRole('tab', { name: 'Captions' }).click();
  await expect(page.locator('[data-style=minimal]')).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByTestId('caption-position')).toHaveValue('top');

  await page.getByTestId('export-button').click();
  const dialog = page.locator('dialog[open]');
  await expect(dialog).toBeVisible();
  await dialog.getByLabel('The whole timeline as one video').check();
  await page.selectOption('[data-testid=export-preset]', 'draft-720');
  await page.fill('[data-testid=export-folder]', 'out');
  await dialog.getByLabel(/Burn in captions \(Minimal style\)/).check();
  const sent = page.waitForRequest((r) => r.url().includes('/compose/export'));
  await page.getByTestId('start-export').click();
  expect((await sent).postDataJSON()).toMatchObject({
    captions: 'minimal',
    caption_position: 'top',
  });
  await expect(page.getByTestId('queue-row').first()).toHaveAttribute('data-state', 'done', {
    timeout: 90_000,
  });
});
