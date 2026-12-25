import type { Page } from '@playwright/test';
import { test, expect, openEditor, timeline, type App } from './fixtures';

// Picture and sound as separate clips (SPL-199, SPL-200): a click picks a clip with its linked clips, Alt-click picks
// one, the context menu detaches the sound, and a delete of the sound leaves the picture.

const clip = (page: Page, id: string) => page.locator(`[data-clip-id="${id}"]`).first();
const selected = (page: Page) => page.locator('[data-testid=clip][aria-selected=true]');

async function mainClip(app: App) {
  return (await timeline(app)).tracks[0]!.clips[0]!;
}
async function allClips(app: App) {
  return (await timeline(app)).tracks.flatMap((t) => t.clips);
}

test('a click picks a picture with its sound, Alt-click picks one, and the toggle stops the pairing', async ({
  page,
  app,
}) => {
  const first = await mainClip(app);
  app.applyOps([{ op: 'detach_audio', id: 'snd', clip: first.id }]);
  await openEditor(page, app);
  await expect(clip(page, 'snd')).toBeVisible({ timeout: 20_000 });

  await clip(page, first.id).click();
  await expect(selected(page)).toHaveCount(2); // the picture and its linked sound

  await clip(page, 'snd').click({ modifiers: ['Alt'] });
  await expect(selected(page)).toHaveCount(1);
  await expect(clip(page, 'snd')).toHaveAttribute('aria-selected', 'true');

  await page.getByTestId('linked-toggle').click();
  await clip(page, first.id).click();
  await expect(selected(page)).toHaveCount(1);
});

test('the menu detaches the sound, and Delete on the sound alone keeps the picture', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  const first = await mainClip(app);
  await clip(page, first.id).first().click({ button: 'right' });
  await page.getByTestId('menu-detach').click();
  await expect.poll(async () => (await allClips(app)).length).toBe(2);
  const sound = (await allClips(app)).find((c) => c.id !== first.id)!;
  expect(sound.link).toBeTruthy();
  expect((await mainClip(app)).gain).toBe(0);

  await clip(page, sound.id).click({ modifiers: ['Alt'] });
  await page.keyboard.press('Delete');
  await expect.poll(async () => (await allClips(app)).length).toBe(1);
  expect((await allClips(app))[0]!.id).toBe(first.id);
});

test('trimming the picture trims its sound too', async ({ page, app }) => {
  const first = await mainClip(app);
  app.applyOps([{ op: 'detach_audio', id: 'snd', clip: first.id }]);
  await openEditor(page, app);
  await expect(clip(page, 'snd')).toBeVisible({ timeout: 20_000 });
  app.applyOps([{ op: 'trim_clip', clip: first.id, out: first.out_point - 5 }]);
  await page.reload();
  await expect(clip(page, 'snd')).toBeVisible({ timeout: 20_000 });
  const clips = await allClips(app);
  const picture = clips.find((c) => c.id === first.id)!;
  const sound = clips.find((c) => c.id === 'snd')!;
  expect(sound.out_point).toBeCloseTo(picture.out_point, 3);
  expect(sound.duration).toBeCloseTo(picture.duration, 3);
});

test('Alt-click on the sound lane of a whole clip picks only its audio half', async ({
  page,
  app,
}) => {
  await openEditor(page, app);
  const first = await mainClip(app);
  const sound = page.locator(`[data-lane-id$=":audio"] [data-clip-id="${first.id}"]`);
  const picture = page.locator(`[data-kind=video] [data-clip-id="${first.id}"]`);
  await sound.click({ modifiers: ['Alt'] });
  await expect(sound).toHaveAttribute('aria-selected', 'true');
  await expect(picture).toHaveAttribute('aria-selected', 'false');
  await picture.click();
  await expect(sound).toHaveAttribute('aria-selected', 'true');
  await expect(picture).toHaveAttribute('aria-selected', 'true');
});
