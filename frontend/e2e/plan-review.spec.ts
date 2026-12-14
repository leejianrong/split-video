import { test, expect, openEditor, runQuickAction, timeline } from './fixtures';

// Plan review (SPL-165): the highlights become a plan to check before anything is written. The totals come from the
// engine's dry run, a toggle changes them, and Apply replaces the timeline in one step that undo reverses.

test('plan review: toggle a section, the totals follow, apply once, undo once', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  await runQuickAction(page, 'highlights');
  await page.getByTestId('review-highlights').click();
  await expect(page.getByTestId('highlight-card').first()).toBeVisible();
  const before = await timeline(app);

  await page.getByTestId('review-plan').click();
  const dialog = page.getByTestId('plan-review');
  const spans = dialog.getByTestId('plan-span');
  await expect(dialog.getByTestId('plan-output')).toBeVisible();
  const count = await spans.count();
  test.skip(count < 2, 'needs at least two highlights to toggle one');
  const total = await dialog.getByTestId('plan-output').innerText();

  await spans.nth(1).getByTestId('plan-span-toggle').uncheck();
  await expect(dialog.getByTestId('plan-output')).not.toHaveText(total);
  // The dry run wrote nothing.
  expect((await timeline(app)).revision).toBe(before.revision);

  await page.getByTestId('plan-apply').click();
  await expect(dialog).toBeHidden();
  const after = await timeline(app);
  expect(after.revision).toBe(before.revision + 1);
  expect(after.tracks.flatMap((t) => t.clips).length).toBeGreaterThanOrEqual(count - 1);

  await page.getByRole('button', { name: 'Undo' }).click();
  await expect
    .poll(async () => (await timeline(app)).tracks.flatMap((t) => t.clips).length)
    .toBe(before.tracks.flatMap((t) => t.clips).length);
});
