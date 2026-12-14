import { test, expect, openEditor, timeline } from './fixtures';

// faster-whisper is an optional add-on and not in CI, so the transcript the tab reads is served by a route handler;
// the playhead, the clips and the readout are the real app.
const WORDS = ['alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot'].map((word, i) => ({
  word: ` ${word}`,
  start: 1 + i * 2,
  end: 2 + i * 2,
  probability: 1,
}));
const TRANSCRIPT = {
  asset: 'gig.mp4',
  duration: 14,
  language: 'en',
  language_probability: 1,
  model: 'test',
  vad: false,
  version: 1,
  segments: [
    { start: 1, end: 6, text: 'alpha bravo charlie', words: WORDS.slice(0, 3) },
    { start: 7, end: 12, text: 'delta echo foxtrot', words: WORDS.slice(3) },
  ],
};

test('transcript: search, click a word to seek, current word follows the playhead', async ({
  page,
  app,
}) => {
  await page.route('**/api/v1/assets/*/transcript', (route) => route.fulfill({ json: TRANSCRIPT }));
  await openEditor(page, app);
  const first = (await timeline(app)).tracks.flatMap((t) => t.clips)[0]!;
  await page.getByRole('tab', { name: 'Transcript' }).click();

  const words = page.getByTestId('transcript-word');
  await expect(words).toHaveCount(6);

  await page.getByTestId('transcript-search').fill('echo');
  await expect(page.getByTestId('transcript-segment')).toHaveCount(1);
  await page.getByTestId('transcript-search').fill('');

  // Click "delta" (source second 7): the playhead goes to where that second is on the timeline.
  await words.nth(3).click();
  const expected = first.start + (7 - first.in_point) / first.speed;
  await expect(page.getByTestId('readout')).toContainText(
    `${Math.floor(expected / 60)}:${String(Math.floor(expected % 60)).padStart(2, '0')}`,
  );
  await expect(words.nth(3)).toHaveAttribute('aria-current', 'true');
  await words.nth(1).click();
  await expect(words.nth(1)).toHaveAttribute('aria-current', 'true');
});
