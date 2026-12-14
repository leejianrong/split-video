import { test, expect, openEditor, timeline } from './fixtures';

// Empty states and inline help (SPL-95): every tab, the timeline and the inspector say what is missing and offer the
// next step.

test('tabs: Text, Audio, Effects and Captions each offer a next step', async ({ page, app }) => {
  await openEditor(page, app);
  await expect(page.getByTestId('inspector-hint')).toBeVisible();

  // Captions: no transcript yet, so the way to get one is right there.
  await page.getByRole('tab', { name: 'Captions' }).click();
  await expect(page.getByTestId('transcribe-notice')).toContainText(
    'Captions are made from the transcript.',
  );
  await expect(page.getByTestId('transcribe-notice').getByTestId('transcribe')).toBeVisible();

  // Audio: where music comes from.
  await page.getByRole('tab', { name: 'Audio' }).click();
  await expect(page.getByTestId('panel-empty')).toContainText('No music or sounds yet.');
  await page.getByTestId('open-media').click();
  await expect(page.getByTestId('media-tab')).toBeVisible();

  // Effects: points at the inspector, and the button selects a clip so it shows.
  await page.getByRole('tab', { name: 'Effects' }).click();
  await expect(page.getByTestId('panel-empty')).toContainText('Coming later.');
  await page.getByTestId('show-clip-settings').click();
  await expect(page.getByTestId('clip-inspector')).toBeVisible();

  // Text: Add a title puts one on the timeline, selects it and the tab then lists it.
  await page.getByRole('tab', { name: 'Text' }).click();
  await expect(page.getByTestId('panel-empty')).toContainText('No titles yet.');
  await page.getByTestId('add-title').click();
  await expect(page.getByTestId('inspector-text')).toBeVisible();
  await expect(page.getByTestId('clip-row')).toHaveCount(1);
  const titles = (await timeline(app)).tracks
    .flatMap((t) => t.clips)
    .filter((c) => c.id.startsWith('title'));
  expect(titles).toHaveLength(1);
});

test('timeline: with no clips it says what to do and has an Import button', async ({
  page,
  app,
}) => {
  // The server puts a recording's own clip on its timeline whenever it is empty, so the empty timeline is shown by
  // answering the timeline request without clips.
  await page.route('**/api/v1/project/timeline?*', async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { tracks: { clips: unknown[] }[] };
    for (const track of body.tracks) track.clips = [];
    await route.fulfill({ response, json: body });
  });
  await page.goto(`${app.baseURL}/app/#/p/gig.mp4`);
  await expect(page.getByTestId('timeline-empty')).toContainText(
    'Drag material here and start to create',
  );
  await expect(page.getByTestId('timeline-import')).toBeVisible();
});
