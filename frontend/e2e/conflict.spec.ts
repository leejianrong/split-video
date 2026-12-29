import { test, expect, openEditor, timeline } from './fixtures';

// An agent saves while the browser is mid-edit (SPL-230): the browser's write carries a stale revision and the server
// answers 409. The latest version is shown, nothing is overwritten, and the user can apply their change again.
test('a save that loses to an agent shows theirs and offers to apply mine again', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  await expect(page.locator('[data-clip-id]').first()).toBeVisible({ timeout: 20_000 });
  const first = (await timeline(app)).tracks[0]!.clips[0]!;
  const count = () => timeline(app).then((t) => t.tracks.flatMap((tr) => tr.clips).length);

  // The agent's write lands after the browser has built its request, so the request goes out with the old revision.
  let raced = false;
  await page.route('**/api/v1/project/ops*', async (route) => {
    if (!raced) {
      raced = true;
      app.applyOps([{ op: 'add_clip', id: 'agent-c', asset: first.asset, in: 0, out: 10 }]);
    }
    await route.continue();
  });

  const ruler = (await page.getByTestId('ruler').boundingBox())!;
  await page.mouse.click(ruler.x + ruler.width * 0.4, ruler.y + ruler.height / 2);
  await page.keyboard.press('s');

  await expect(page.getByText('Changed somewhere else first')).toBeVisible();
  // Theirs is on screen and the split was not applied.
  await expect(page.locator('[data-clip-id="agent-c"]').first()).toBeVisible();
  expect(await count()).toBe(2);

  await page.getByRole('button', { name: 'Apply my change again' }).click();
  await expect.poll(count).toBe(3);
  await expect(page.locator('[data-clip-id="agent-c"]').first()).toBeVisible();
  await expect(page.getByText('Changed somewhere else first')).toHaveCount(0);
});
