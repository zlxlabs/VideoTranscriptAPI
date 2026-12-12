import { expect, test, type Page } from '@playwright/test';
import { resetBackend } from '../reset-backend';

const baseURL = process.env.VTA_BROWSER_PORT ? `http://127.0.0.1:${process.env.VTA_BROWSER_PORT}` : '';
const browserErrors = new WeakMap<Page, string[]>();

test.beforeEach(async ({ page, request }) => {
  if (!baseURL) throw new Error('VTA_BROWSER_PORT must be set by the browser test runner');
  const errors: string[] = [];
  browserErrors.set(page, errors);
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('requestfailed', (request) => errors.push(`request failed: ${request.url()}`));
  page.on('response', (response) => { if (response.status() >= 400) errors.push(`HTTP ${response.status()}: ${response.url()}`); });
  await resetBackend(request, baseURL);
});

test.afterEach(async ({ page }) => {
  expect(browserErrors.get(page)).toEqual([]);
});

test('original caption visibility, escaping and language', async ({ page }) => {
  await page.goto('/view/browser-fixture-view?caption=multiline');
  const caption = page.locator('#original-caption');
  await expect(caption).toBeVisible();
  await expect(caption).not.toHaveAttribute('open', '');
  await caption.locator('summary').click();
  const content = caption.locator('.original-caption-content');
  await expect(content).toBeVisible();
  await expect(content).toContainText('Second line <script>window.captionExecuted = true</script>');
  await expect(content).toHaveCSS('white-space', 'pre-wrap');
  expect(await content.innerText()).toContain('First line\nSecond line');
  expect(await page.evaluate(() => (window as unknown as { captionExecuted?: boolean }).captionExecuted)).toBeUndefined();
  await expect(content.locator('script')).toHaveCount(0);
  await page.goto('/view/browser-fixture-view?caption=empty');
  await expect(caption).toHaveCount(0);
  await page.goto('/view/browser-fixture-view?caption=same');
  await expect(caption).toHaveCount(0);
  await page.goto('/view/browser-fixture-view?caption=multiline&lang=en');
  await expect(caption.locator('summary')).toHaveText('Original caption');
});
