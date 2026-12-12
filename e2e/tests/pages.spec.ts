import { expect, test, type Page } from '@playwright/test';
import { resetBackend } from '../reset-backend';

const baseURL = process.env.VTA_BROWSER_PORT
  ? `http://127.0.0.1:${process.env.VTA_BROWSER_PORT}`
  : '';
const browserErrors = new WeakMap<Page, string[]>();

function observeBrowser(page: Page): void {
  const errors: string[] = [];
  browserErrors.set(page, errors);
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(`console: ${message.text()}`);
  });
  page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));
  page.on('requestfailed', (request) => {
    errors.push(`request failed: ${request.method()} ${request.url()} (${request.failure()?.errorText})`);
  });
  page.on('response', (response) => {
    if (response.status() >= 400) {
      errors.push(`HTTP ${response.status()}: ${response.request().method()} ${response.url()}`);
    }
  });
}

test.beforeEach(async ({ page, request }) => {
  if (!baseURL) throw new Error('VTA_BROWSER_PORT must be set by the browser test runner');
  observeBrowser(page);
  page.context().on('page', observeBrowser);
  await resetBackend(request, baseURL);
});

test.afterEach(async ({ page }) => {
  for (const observedPage of page.context().pages()) {
    expect(browserErrors.get(observedPage) ?? []).toEqual([]);
  }
});

async function enableA7s(page: Page, request: import('@playwright/test').APIRequestContext) {
  const response = await request.post(`${baseURL}/__e2e__/a7s`, { data: { site_key: 's_test_site' } });
  expect(response.ok()).toBeTruthy();
  await page.route('**/js/a7s.js', (route) => route.fulfill({ status: 200, contentType: 'application/javascript', body: '' }));
}

async function expectA7s(page: Page, name: string, props: Record<string, unknown>) {
  await expect.poll(() => page.evaluate(() => {
    const a7s = (window as unknown as { a7s: { q?: IArguments[] } }).a7s;
    return (a7s.q || []).map((args) => Array.from(args));
  })).toContainEqual([name, props]);
}

test('submission page sends selected URL and shows the accepted task', async ({ page, request: api }) => {
  await enableA7s(page, api);
  await page.goto('/add_task_by_web');
  await expect(page.getByRole('heading', { name: '视频转录服务' })).toBeVisible();
  await page.locator('#advanced-toggle').click();
  await page.locator('#bearer-token').fill('browser-fixture-token');
  await page.locator('#share-content').fill('https://www.youtube.com/watch?v=browser-fixture');
  await expect(page.locator('.url-option').first()).toBeVisible();

  const submitted = page.waitForRequest((request) =>
    request.url().endsWith('/api/transcribe') && request.method() === 'POST');
  await page.locator('#submit-btn').click();
  const request = await submitted;
  expect(request.postDataJSON()).toEqual({
    url: 'https://www.youtube.com/watch?v=browser-fixture',
    use_speaker_recognition: false,
  });
  await expect(page.locator('#status-content')).toContainText('任务提交成功！');
  await expectA7s(page, 'task_submitted', { source: 'url', speaker_recognition: false });
  await expect(page.locator('#status-content a[href="/view/browser-fixture-view"]')).toBeVisible();
});

test('history query renders a seeded task and opening it marks it read', async ({ page, request }) => {
  await enableA7s(page, request);
  await page.goto('/static/history.html');
  await page.locator('#apiKeyInput').fill('browser-fixture-token');
  await page.locator('#historyQueryBtn').click();
  const row = page.locator('.task-row[data-vt="browser-fixture-view"]');
  await expect(row.locator('.task-title')).toHaveText('浏览器回归历史样本');
  await expectA7s(page, 'history_queried', { has_filter: true });
  await expect(row.locator('.read-dot')).toHaveCount(1);

  const popupPromise = page.waitForEvent('popup');
  await row.click();
  const popup = await popupPromise;
  await expectA7s(page, 'transcript_opened', { from: 'history' });
  await expect(popup.locator('h1')).toHaveText('浏览器回归示例');
  await expect(row).toHaveClass(/read/);
  await expect(row.locator('.read-dot')).toHaveCount(0);
});

test('public reading page displays transcript and opens a working text export', async ({ page, request }) => {
  await enableA7s(page, request);
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.goto('/view/browser-fixture-view');
  await page.locator('.quick-copy-btn:not(.deep-read-prompt-btn)[data-path*="?raw="]').click();
  await expectA7s(page, 'content_copied', { target: 'raw_url' });
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain('/view/browser-fixture-view?raw=calibrated');
  await page.evaluate(() => new Promise<void>((resolve) => {
    (window as unknown as { copyTextToClipboard: (text: string, done: () => void) => void }).copyTextToClipboard('unrelated', resolve);
  }));
  const copyEvents = await page.evaluate(() => ((window as unknown as { a7s: { q: IArguments[] } }).a7s.q || []).filter((args) => args[0] === 'content_copied').length);
  expect(copyEvents).toBe(1);
  await page.evaluate(() => { Object.defineProperty(navigator, 'share', { configurable: true, value: () => Promise.resolve() }); });
  await page.locator('.share-summary-btn').click();
  await expectA7s(page, 'summary_shared', { method: 'web_share' });
  await page.evaluate(() => { Object.defineProperty(navigator, 'share', { configurable: true, value: () => Promise.reject(new DOMException('cancelled', 'AbortError')) }); });
  await page.locator('.share-summary-btn').click();
  const shareEvents = await page.evaluate(() => ((window as unknown as { a7s: { q: IArguments[] } }).a7s.q || []).filter((args) => args[0] === 'summary_shared').length);
  expect(shareEvents).toBe(1);
  const ossBar = page.locator('.oss-bar');
  await expect(ossBar).toBeVisible();
  await expect(ossBar.locator('a[href="https://github.com/zlxlabs/VideoTranscriptAPI"]')).toBeVisible();
  await expect(ossBar.locator('a[href="https://x.com/bylixing"]')).toBeVisible();

  // Assert oss-bar does not overflow in 375px mobile viewport
  await page.setViewportSize({ width: 375, height: 667 });
  await expect(ossBar).toContainText('张立行');
  const isNotOverflowing = await ossBar.evaluate((el) => el.scrollWidth <= el.clientWidth);
  expect(isNotOverflowing).toBe(true);
  await page.setViewportSize({ width: 1280, height: 720 });

  await expect(page.locator('#calibrated-content-block')).toContainText(
    '隔离浏览器夹具中的正文，验证公开阅读与导出。');
  const exportMenu = page.locator('.export-links-details');
  await exportMenu.locator('summary').click();
  const rawExport = page.getByTitle('导出校对文本（纯文本）');
  await expect(rawExport).toHaveAttribute('href', '/view/browser-fixture-view?raw=calibrated&lang=zh-CN');
  for (const format of ['raw', 'page']) {
    for (const kind of ['calibrated', 'summary', 'transcript']) {
      const link = page.locator(`.export-links-content a[href*="?${format}=${kind}"]`);
      await expect(link).toHaveAttribute('data-a7s-event', 'export_clicked');
      await expect(link).toHaveAttribute('data-a7s-prop-format', format);
      await expect(link).toHaveAttribute('data-a7s-prop-kind', kind);
    }
    const notes = page.locator(`.export-links-content a[href*="?${format}=notes"]`);
    if (await notes.count()) {
      await expect(notes).toHaveAttribute('data-a7s-event', 'export_clicked');
      await expect(notes).toHaveAttribute('data-a7s-prop-format', format);
      await expect(notes).toHaveAttribute('data-a7s-prop-kind', 'notes');
    }
  }
  await rawExport.click();
  await expect(page.locator('body')).toContainText('隔离浏览器夹具中的正文，验证公开阅读与导出。');

  await page.goto('/view/browser-fixture-view');
  await page.locator('.export-links-details summary').click();
  const htmlExport = page.getByTitle('导出校对文本（HTML 页面）');
  await expect(htmlExport).toHaveAttribute('href', '/view/browser-fixture-view?page=calibrated&lang=zh-CN');
  await htmlExport.click();
  await expect(page.getByRole('heading', { name: '浏览器回归示例' })).toBeVisible();
  await expect(page.locator('body')).toContainText('隔离浏览器夹具中的正文，验证公开阅读与导出。');
  const sourceLink = page.getByRole('link', { name: '原始链接' });
  await expect(sourceLink).toHaveAttribute('href', 'https://www.youtube.com/watch?v=fixture');
  const csp = await page.evaluate(() => {
    const meta = document.querySelector('meta[http-equiv="Content-Security-Policy"]');
    return meta ? meta.getAttribute('content') : '';
  });
  const headerCsp = (await page.request.get(page.url())).headers()['content-security-policy'] || '';
  expect(headerCsp || csp).toContain("default-src 'self'");
  const dialogs: string[] = [];
  page.on('dialog', (dialog) => {
    dialogs.push(dialog.message());
    void dialog.dismiss();
  });
  await page.route('https://www.youtube.com/watch?v=fixture', (route) =>
    route.fulfill({ status: 200, contentType: 'text/html', body: 'Fixture source' }),
  );
  await sourceLink.click();
  expect(dialogs).toEqual([]);
});

test('share page identifies unresolved speaker names without warning of bad separation', async ({ page }) => {
  await page.goto('/view/browser-fixture-view');
  const warnings = page.locator('#calibrated-content-block .speaker-risk-warning');
  await expect(warnings).toHaveCount(1);
  await expect(warnings).toHaveAttribute('data-speaker-risk', 'names_unresolved');
  await expect(warnings).toHaveText('部分说话人姓名未识别');
  await expect(page.getByText('本集说话人区分可能不准', { exact: true })).toHaveCount(0);
});

test('share page warns about potentially inaccurate speaker separation', async ({ page }) => {
  await page.goto('/view/browser-fixture-view?speaker-risk=semantic_contradiction_detected');
  const warnings = page.locator('#calibrated-content-block .speaker-risk-warning');
  await expect(warnings).toHaveCount(1);
  await expect(warnings).toHaveAttribute('data-speaker-risk', 'segmentation');
  await expect(warnings).toHaveText('本集说话人区分可能不准');
});

const ROSTER_VIEW = 'browser-speaker-roster-view';

test('speaker roster renders ordered pills with share, badges and long-tail collapse', async ({ page }) => {
  await page.goto(`/view/${ROSTER_VIEW}`);
  const roster = page.locator('.speaker-roster');
  await expect(roster).toBeVisible();
  await expect(roster).toHaveAttribute('data-copy-exclude', 'true');

  const pills = roster.locator('.roster-pill[data-speaker-key]');
  await expect(pills).toHaveCount(8);
  await expect(pills.first()).toContainText('小俊');
  await expect(pills.first()).toContainText('29%');
  await expect(pills.nth(1)).toContainText('Alexender Maximilian Bartholomew Fitzgerald III');
  await expect(roster.locator('.speaker-level-badge[data-speaker-level="medium"]')).toContainText('推测');
  await expect(roster.locator('.speaker-override-status[data-override-status="suspect"]')).toContainText('待核实');
  await expect(roster.locator('.roster-more')).toHaveText('其余 2 位 · 14%');
  await expect(roster.locator('[data-roster-all]')).toContainText('全部');

  // DOM contract: chapter jump anchors and segment metadata survive the redesign.
  await expect(page.locator('.dialog-item')).toHaveCount(14);
  await expect(page.locator('#dlg-0[data-speaker-key="Speaker1"][data-start-time="00:00:01"]')).toHaveCount(1);
  await expect(page.locator('#calibrated-content-block .speaker-risk-warning[data-speaker-risk="names_unresolved"]')).toHaveCount(1);

  // Tiered short names inside the body: dual-evidence alias shows the short
  // dialog name, the full inference chain only lives in the hover title.
  const highTag = page.locator('.dialog-item#dlg-0 .speaker-tag');
  await expect(highTag).toContainText('小俊');
  await expect(highTag).not.toContainText('作者关联推测');
  await expect(highTag).toHaveAttribute('title', /说话人1｜作者关联推测:张小珺｜对话称:小俊/);
  await expect(highTag).not.toHaveAttribute('data-speaker-level');
  await expect(page.locator('#dlg-1 .speaker-tag')).toContainText('Alexender Maximilian Bartholomew Fitzgerald III');
  await expect(page.locator('#dlg-1 .speaker-tag')).toHaveAttribute('data-confidence-level', 'medium');
  const lowTag = page.locator('#dlg-3 .speaker-tag');
  await expect(lowTag).toContainText('Sam Altman');
  await expect(lowTag).toHaveAttribute('data-confidence-level', 'low');
});

test('speaker roster click and keyboard highlight segments, copy excludes roster text', async ({ page }) => {
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.goto(`/view/${ROSTER_VIEW}`);

  const pill = page.locator('.roster-pill[data-speaker-key="Speaker1"]');
  await pill.click();
  await expect(page.locator('.dialog-item.is-speaker-highlighted')).toHaveCount(4);
  await expect(page.locator('.dialog-item.is-speaker-dimmed')).toHaveCount(10);
  await expect(pill).toHaveAttribute('aria-pressed', 'true');

  // Clicking the same pill again restores the full transcript.
  await pill.click();
  await expect(page.locator('.dialog-item.is-speaker-highlighted')).toHaveCount(0);
  await expect(page.locator('.dialog-item.is-speaker-dimmed')).toHaveCount(0);

  // Keyboard activation works too, and "All" clears the highlight.
  await pill.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.dialog-item.is-speaker-highlighted')).toHaveCount(4);
  await page.locator('.roster-pill[data-roster-all]').click();
  await expect(page.locator('.dialog-item.is-speaker-highlighted')).toHaveCount(0);
  await expect(pill).toHaveAttribute('aria-pressed', 'false');

  // Copying the body keeps every segment but never roster control text.
  await page.locator('#calibrated-section .copy-content-btn').click();
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied).toContain('欢迎收听本期节目');
  expect(copied).toContain('下一期也想听到更多旅途见闻');
  expect(copied).toContain('一位拥有超长名称的播客主播用来验证窄屏换行的中文名字示例');
  expect(copied).not.toContain('本集说话人');
  expect(copied).not.toContain('其余 2 位');
  expect(copied).not.toContain('29%');
});

test('names_unresolved uses a softer info style than the segmentation warning', async ({ page }) => {
  await page.goto(`/view/${ROSTER_VIEW}`);
  const infoBg = await page
    .locator('.speaker-risk-warning[data-speaker-risk="names_unresolved"]')
    .evaluate((el) => getComputedStyle(el).backgroundColor);
  await page.goto(`/view/${ROSTER_VIEW}?speaker-risk=semantic_contradiction_detected`);
  const warnBg = await page
    .locator('.speaker-risk-warning[data-speaker-risk="segmentation"]')
    .evaluate((el) => getComputedStyle(el).backgroundColor);
  expect(infoBg).not.toBe(warnBg);
});

test('speaker roster page survives theme toggle with highlight intact', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.goto(`/view/${ROSTER_VIEW}`);
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await expect(page.locator('.speaker-roster')).toBeVisible();
  await page.locator('#theme-toggle').click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
  await expect(page.locator('.speaker-roster')).toBeVisible();
  await page.locator('.roster-pill[data-speaker-key="Speaker1"]').click();
  await expect(page.locator('.dialog-item.is-speaker-highlighted')).toHaveCount(4);
  await expect(page.locator('.dialog-item.is-speaker-dimmed')).toHaveCount(10);
});

test('home page smoke: production landing content and entry links render', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'VideoTranscriptAPI' })).toBeVisible();
  await expect(page.getByRole('link', { name: /提交任务/ })).toHaveAttribute('href', '/add_task_by_web');
  await expect(page.getByRole('link', { name: /任务历史/ })).toHaveAttribute('href', '/static/history.html');
});

test('submission page smoke: actual form and navigation are available', async ({ page }) => {
  await page.goto('/add_task_by_web');
  await expect(page.locator('#transcribe-form')).toBeVisible();
  await expect(page.locator('#share-content')).toBeVisible();
  await expect(page.locator('#submit-btn')).toBeDisabled();
});

test('history page smoke: authentication and task list controls render', async ({ page }) => {
  await page.goto('/static/history.html');
  await expect(page.getByRole('heading', { name: '任务历史' })).toBeVisible();
  await expect(page.locator('#apiKeyInput')).toBeVisible();
  await expect(page.locator('#historyQueryBtn')).toBeVisible();
});

test('processing view smoke: processing state is visible', async ({ page }) => {
  await page.goto('/view/processing');
  await expect(page.getByRole('heading', { name: /转录处理中/ })).toBeVisible();
  await expect(page.getByRole('button', { name: /刷新页面/ })).toBeVisible();
});

test('processing view shows current stage and completed stages', async ({ page }) => {
  await page.goto('/view/processing');
  const stageProgress = page.locator('.stage-progress');
  await expect(stageProgress).toBeVisible();
  await expect(stageProgress).toContainText('当前阶段');
  await expect(stageProgress).toContainText('下载');
  await expect(stageProgress).toContainText(/已进行 \d+ 分 \d+ 秒/);
  await expect(stageProgress).toContainText('已完成阶段');
  await expect(stageProgress).toContainText('转录（耗时 1 分 5 秒）');
});

test('failed view smoke: error state is visible', async ({ page }) => {
  await page.goto('/view/failed');
  await expect(page.getByRole('heading', { name: /出现错误/ })).toBeVisible();
  await expect(page.getByText('夹具失败状态')).toBeVisible();
});

test('cleaned view smoke: cleanup state and recovery guidance are visible', async ({ page }) => {
  await page.goto('/view/cleaned');
  await expect(page.getByRole('heading', { name: /内容已清理/ })).toBeVisible();
  await expect(page.getByText(/重新获取转录/)).toBeVisible();
});

test('share view with card emits twitter large image and og tags', async ({ page }) => {
  const token = 'browser-fixture-view-og';
  const headline = 'Fixture "headline" & alt';
  await page.goto(`/view/${token}`);
  await expect(page.locator('meta[name="twitter:card"]')).toHaveAttribute(
    'content',
    'summary_large_image',
  );
  await expect(page.locator('meta[property="og:image"]')).toHaveAttribute(
    'content',
    `${baseURL}/og/${token}.png?v=1&lang=zh-CN`,
  );
  await expect(page.locator('meta[property="og:image:width"]')).toHaveAttribute(
    'content',
    '1200',
  );
  await expect(page.locator('meta[property="og:image:height"]')).toHaveAttribute(
    'content',
    '630',
  );
  await expect(page.locator('meta[name="twitter:image:alt"]')).toHaveAttribute(
    'content',
    headline,
  );
  await expect(page.locator('meta[property="og:description"]')).toHaveAttribute(
    'content',
    'First fixture point',
  );
});

test('share view without card omits twitter card and og image tags', async ({ page }) => {
  await page.goto('/view/browser-fixture-view');
  await expect(page.locator('meta[name="twitter:card"]')).toHaveCount(0);
  await expect(page.locator('meta[property="og:image"]')).toHaveCount(0);
});

test('A7s is disabled by default and can be enabled for all HTML entry pages', async ({ page, request }) => {
  const entryPaths = [
    '/',
    '/add_task_by_web',
    '/static/history.html',
    '/view/browser-fixture-view',
    '/view/browser-fixture-view?page=calibrated',
  ];

  const a7sSelector =
    'head script[defer][src="/js/a7s.js"][data-site="s_test_site"][data-api="/api/event"]' +
    '[data-scroll-depth][data-outbound-links][data-file-downloads][data-form-submissions][data-hash-routing]';

  for (const entryPath of entryPaths) {
    await page.goto(entryPath);
    await expect(page.locator('head script[src="/js/a7s.js"]'), entryPath).toHaveCount(0);
    expect(await page.evaluate(() => typeof (window as unknown as { a7s?: unknown }).a7s)).toBe('undefined');
  }

  const enable = await request.post(`${baseURL}/__e2e__/a7s`, { data: { site_key: 's_test_site' } });
  expect(enable.ok()).toBeTruthy();
  for (const entryPath of entryPaths) {
    const scriptResponsePromise = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === '/js/a7s.js' &&
        response.request().method() === 'GET',
    );
    await page.goto(entryPath);
    const scriptResponse = await scriptResponsePromise;
    expect(scriptResponse.status(), `${entryPath} /js/a7s.js status`).toBe(200);
    await expect(page.locator(a7sSelector), `${entryPath} A7s script tag`).toHaveCount(1);
    const a7sType = await page.evaluate(
      () => typeof (window as unknown as { a7s?: unknown }).a7s,
    );
    expect(a7sType, `${entryPath} window.a7s`).toBe('function');
  }
});
