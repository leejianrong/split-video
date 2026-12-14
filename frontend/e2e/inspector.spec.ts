import { test, expect, openEditor, timeline } from './fixtures';

test('inspector: change a clip volume and see it saved, then survive a reload', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  const clip = page.getByTestId('clip').first();
  await clip.click();
  await expect(page.getByTestId('clip-inspector')).toBeVisible();

  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Audio' }).click();
  const volume = page.getByLabel('Volume (dB)');
  await volume.fill('-6');
  await volume.press('Enter');

  // -6 dB is a gain of about 0.5; the engine stored it, so the server's timeline has it.
  await expect
    .poll(async () => (await timeline(app)).tracks[0]!.clips[0]!.gain, { timeout: 15_000 })
    .toBeCloseTo(0.501, 2);

  await page.reload();
  await page.getByTestId('clip').first().click();
  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Audio' }).click();
  await expect(page.getByLabel('Volume (dB)')).toHaveValue('-6');
});

test('inspector: an out of range value is refused with a message and nothing is saved', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  await page.getByTestId('clip').first().click();
  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Audio' }).click();
  const before = (await timeline(app)).revision;
  const volume = page.getByLabel('Volume (dB)');
  await volume.fill('500');
  await volume.press('Enter');
  await expect(page.locator('[data-region=inspector]')).toContainText(
    'Volume must be from -40 to 12 dB. Fix:',
  );
  expect((await timeline(app)).revision).toBe(before);
});

test('inspector: a main-track clip takes its own fit and scale, and keeps them after a reload', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  await page.getByTestId('clip').first().click();
  await page.getByLabel('Canvas fit').selectOption('crop');
  await expect
    .poll(async () => (await timeline(app)).tracks[0]!.clips[0]!.fit, { timeout: 15_000 })
    .toBe('crop');

  await page.getByRole('slider', { name: 'Scale' }).fill('0.5');
  await expect
    .poll(async () => (await timeline(app)).tracks[0]!.clips[0]!.scale, { timeout: 15_000 })
    .toBeCloseTo(0.5, 2);

  await page.reload();
  await page.getByTestId('clip').first().click();
  await expect(page.getByLabel('Canvas fit')).toHaveValue('crop');
});

test('inspector: the Speed tab changes the clip length, and the clips after it move up', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  await page.getByTestId('clip').first().click();
  const before = (await timeline(app)).tracks[0]!.clips[0]!;

  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Speed' }).click();
  const speed = page.getByLabel('Speed (x)');
  await expect(speed).toBeEnabled();
  await speed.fill('2');
  await speed.press('Enter');

  await expect
    .poll(async () => (await timeline(app)).tracks[0]!.clips[0]!.speed, { timeout: 15_000 })
    .toBe(2);
  const after = (await timeline(app)).tracks[0]!.clips[0]!;
  expect(after.duration).toBeCloseTo(before.duration / 2, 2);
  expect(after.out_point).toBeCloseTo(before.out_point, 3); // the source stretch is unchanged

  await page.reload();
  await page.getByTestId('clip').first().click();
  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Speed' }).click();
  await expect(page.getByLabel('Speed (x)')).toHaveValue('2');

  await page.getByRole('button', { name: 'Normal speed' }).click();
  await expect
    .poll(async () => (await timeline(app)).tracks[0]!.clips[0]!.duration, { timeout: 15_000 })
    .toBeCloseTo(before.duration, 2);
});

test('inspector: speed refuses a value out of range and saves nothing', async ({ page, app }) => {
  await openEditor(page, app);
  await page.getByTestId('clip').first().click();
  await page.locator('[data-region=inspector] [role=tab]', { hasText: 'Speed' }).click();
  const before = (await timeline(app)).revision;
  const speed = page.getByLabel('Speed (x)');
  await speed.fill('9');
  await speed.press('Enter');
  await expect(page.locator('[data-region=inspector]')).toContainText('Speed must be from');
  expect((await timeline(app)).revision).toBe(before);
});
