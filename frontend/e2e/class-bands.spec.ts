import { test, expect, openEditor, timeline } from './fixtures';

// The YAMNet model is not in CI, so the classification the lane reads is served by a route handler; the lanes, the
// view mapping and the pixels are the real app. The check: where each band is drawn against the API's seconds.
const region = (start: number, end: number, bucket: string) => ({
  start,
  end,
  bucket,
  score: 0.9,
  secondary: null,
  scores: {},
});
const answer = (regions: ReturnType<typeof region>[], music = 0.3) => ({
  analyzed: true,
  thresholds: { music, singing: 0.3, speech: 0.3, applause_crowd: 0.3, laughter: 0.3 },
  regions,
  lanes: {},
});

for (const size of [
  { width: 1440, height: 900 },
  { width: 1280, height: 720 },
]) {
  test(`class bands sit at the API's times and follow the rethreshold (${size.width}x${size.height})`, async ({
    page,
    app,
  }) => {
    await page.setViewportSize(size);
    const duration = (await timeline(app)).duration;
    const regions = [
      region(0, duration * 0.25, 'speech'),
      region(duration * 0.25, duration * 0.5, 'silence_other'),
      region(duration * 0.5, duration * 0.75, 'music'),
    ];
    await page.route('**/api/v1/classification?*', (route) =>
      route.fulfill({ json: answer(regions) }),
    );
    await page.route('**/api/v1/classification/thresholds?*', (route) =>
      route.fulfill({ json: answer([region(0, duration * 0.1, 'laughter')], 0.9) }),
    );
    await openEditor(page, app);

    await expect(page.getByTestId('class-legend')).toContainText('Applause');
    const bands = page.getByTestId('class-band');
    await expect(bands).toHaveCount(2); // silence is blank space
    const lane = await page.locator('[data-testid=lane][data-kind=main-audio]').boundingBox();
    const ruler = lane!.width;

    for (const [i, r] of [regions[0]!, regions[2]!].entries()) {
      const box = await bands.nth(i).boundingBox();
      expect(await bands.nth(i).getAttribute('data-bucket')).toBe(r.bucket);
      expect(box!.x - lane!.x).toBeCloseTo((r.start / duration) * ruler, 0);
      expect(box!.width).toBeCloseTo(((r.end - r.start) / duration) * ruler, 0);
      // under the waveform: inside the bottom strip of the lane
      expect(box!.y).toBeGreaterThan(lane!.y + lane!.height / 2);
    }
    await expect(page.getByTestId('waveform').first()).toBeVisible();

    // A threshold change asks the server to re-derive the bands (no analysis job); the new ones are drawn.
    await page.getByTestId('class-thresholds-toggle').click();
    await page.getByTestId('threshold-music').fill('0.9');
    await expect(bands).toHaveCount(1);
    await expect(bands.first()).toHaveAttribute('data-bucket', 'laughter');
  });
}
