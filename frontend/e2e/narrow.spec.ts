import { test, expect, openEditor } from './fixtures';

// Small windows (SPL-207): the editor holds together down to 800 px wide, the pages have no sideways scroll on a
// phone-sized window, keyboard focus is visible and reduced motion switches animation off.

test.describe('800 px editor', () => {
  test.use({ viewport: { width: 800, height: 720 } });

  test('shows the editor, not the too-small notice, and nothing spills out sideways', async ({
    page,
    app,
  }) => {
    await openEditor(page, app);
    await expect(page.getByTestId('too-small')).toBeHidden();
    for (const region of ['top-bar', 'left', 'preview', 'inspector', 'timeline']) {
      await expect(page.locator(`[data-region=${region}]`)).toBeVisible();
    }
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    const preview = await page.locator('[data-region=preview]').boundingBox();
    expect(preview!.width).toBeGreaterThanOrEqual(270);
  });
});

test('under 800 px wide the editor says the window is too small', async ({ page, app }) => {
  await page.setViewportSize({ width: 760, height: 720 });
  await page.goto(`${app.baseURL}/app/#/p/gig.mp4`);
  await expect(page.getByTestId('too-small')).toBeVisible();
});

test.describe('phone-sized pages', () => {
  test.use({ viewport: { width: 390, height: 800 } });

  test('the library and the start page do not scroll sideways', async ({ page, app }) => {
    for (const hash of ['#/library', '#/']) {
      await page.goto(`${app.baseURL}/app/${hash}`);
      await page.waitForTimeout(500);
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, hash).toBeLessThanOrEqual(0);
    }
  });
});

test('keyboard focus is visible on the ruler and on a clip', async ({ page, app }) => {
  await openEditor(page, app);
  await page.getByTestId('ruler').focus();
  await page.keyboard.press('Tab');
  const outline = await page.evaluate(() => {
    const el = document.activeElement as HTMLElement;
    const style = getComputedStyle(el);
    return { width: style.outlineWidth, style: style.outlineStyle };
  });
  expect(outline.style).not.toBe('none');
  expect(parseFloat(outline.width)).toBeGreaterThanOrEqual(2);
});

test.describe('reduced motion', () => {
  test.use({ reducedMotion: 'reduce' });

  test('transitions and animations are effectively off', async ({ page, app }) => {
    await openEditor(page, app);
    const duration = await page.evaluate(() => {
      const el = document.querySelector('[data-region=timeline] button') as HTMLElement;
      return parseFloat(getComputedStyle(el).transitionDuration);
    });
    expect(duration).toBeLessThan(0.001);
  });
});
