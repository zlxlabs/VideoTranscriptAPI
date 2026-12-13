import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { expect, test, type APIRequestContext, type Page } from '@playwright/test';
import { resetBackend } from '../reset-backend';

const REPO_ROOT = resolve(process.cwd(), '..');

const staticTitles = JSON.parse(
  readFileSync('../tests/unit/i18n_web/fixtures/baselines/static_titles.json', 'utf8'),
) as { submit: { title: string }; history: { title: string } };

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

async function setLanguage(request: APIRequestContext, language: 'zh-CN' | 'en'): Promise<void> {
  const response = await request.post(`${baseURL}/__e2e__/language`, {
    data: { language },
  });
  if (!response.ok()) {
    throw new Error(`POST /__e2e__/language failed with HTTP ${response.status()}`);
  }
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

test('zh-CN html lang and primary copy stay Chinese', async ({ page }) => {
  await page.goto('/add_task_by_web');
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.getByRole('heading', { name: '视频转录服务' })).toBeVisible();
  await expect(page).toHaveTitle(staticTitles.submit.title);
  expect(await page.locator('body').innerText()).toContain('视频转录服务');

  await page.goto('/static/history.html');
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.getByRole('heading', { name: '任务历史' })).toBeVisible();
  await expect(page).toHaveTitle(staticTitles.history.title);
  expect(await page.locator('body').innerText()).toContain('任务历史');

  await page.goto('/view/browser-fixture-view');
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.getByRole('heading', { name: /内容总结/ })).toBeVisible();
});

const CJK_RE_SOURCE = '[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]';
const EN_PAGES: Array<{ path: string; name: string }> = [
  { path: '/', name: 'home' },
  { path: '/add_task_by_web', name: 'submit' },
  { path: '/static/history.html', name: 'history' },
  { path: '/view/browser-fixture-view', name: 'result' },
  { path: '/view/processing', name: 'processing' },
  { path: '/view/failed', name: 'error' },
  { path: '/view/cleaned', name: 'cleaned' },
];

async function collectCjkHits(page: Page): Promise<string[]> {
  return page.evaluate((reSource: string) => {
    const re = new RegExp(reSource);
    const hits: string[] = [];
    const pushSnippets = (label: string, text: string | null) => {
      if (!text || !re.test(text)) return;
      for (const line of text.split(/\n+/)) {
        const trimmed = line.trim();
        if (trimmed && re.test(trimmed)) {
          hits.push(`${label}: ${trimmed.slice(0, 160)}`);
        }
      }
    };
    pushSnippets('title', document.title);
    const languageNames = new Set(
      Array.from(document.querySelectorAll('.public-language-switch a')).map((el) => (el.textContent || '').trim()),
    );
    const bodyLines = (document.body ? document.body.innerText : '').split(/\n+/);
    pushSnippets('body', bodyLines.filter((line) => !languageNames.has(line.trim())).join('\n'));
    for (const el of Array.from(document.querySelectorAll('[placeholder], [aria-label], [title]'))) {
      pushSnippets('placeholder', el.getAttribute('placeholder'));
      pushSnippets('aria-label', el.getAttribute('aria-label'));
      pushSnippets('title-attr', el.getAttribute('title'));
    }
    return hits;
  }, CJK_RE_SOURCE);
}

test('en html lang and primary copy switch after fixture language change', async ({ page, request }) => {
  await setLanguage(request, 'en');

  await page.goto('/');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('link', { name: /Submit a task/ })).toBeVisible();

  await page.goto('/add_task_by_web');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: 'Video transcription' })).toBeVisible();

  await page.goto('/static/history.html');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: 'Task history' })).toBeVisible();

  await page.goto('/view/browser-fixture-view');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: /Summary/ })).toBeVisible();
  await expect(page.locator('.deep-read-prompt-btn')).toContainText('Copy deep-read prompt');
  const promptPayload = await page.locator('.deep-read-prompt-btn').getAttribute('data-template');
  expect(JSON.parse(promptPayload || 'null')).toContain('Read the full proofread podcast transcript');

  await page.goto('/view/processing');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: /Transcription in progress/ })).toBeVisible();
  await expect(page.getByRole('link', { name: 'English' })).toHaveAttribute(
    'href',
    '/view/processing?lang=en',
  );

  await page.goto('/view/failed');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: /Something went wrong/ })).toBeVisible();
  await expect(page.getByRole('link', { name: 'English' })).toHaveAttribute(
    'href',
    '/view/failed?lang=en',
  );

  await page.goto('/view/cleaned');
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: /Content cleaned up/ })).toBeVisible();
  await expect(page.getByRole('link', { name: 'English' })).toHaveAttribute(
    'href',
    '/view/cleaned?lang=en',
  );
});

test('en pages expose no CJK in title, body text, or labeled attributes', async ({ page, request }) => {
  await setLanguage(request, 'en');
  const failures: string[] = [];
  for (const pageInfo of EN_PAGES) {
    await page.goto(pageInfo.path);
    const hits = await collectCjkHits(page);
    if (hits.length > 0) {
      failures.push(`${pageInfo.name} ${pageInfo.path}\n  ${hits.join('\n  ')}`);
    }
  }
  expect(failures, failures.join('\n\n')).toEqual([]);
});

test('public share page switches UI language while preserving original content and clipboard payloads', async ({ page }) => {
  await page.goto('/view/browser-fixture-view?source=share');
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await page.getByRole('link', { name: 'English' }).click();

  await expect(page).toHaveURL(/source=share&lang=en$/);
  await expect(page.locator('html')).toHaveAttribute('lang', 'en');
  await expect(page.getByRole('heading', { name: /Summary/ })).toBeVisible();
  await expect(page.locator('#calibrated-content-block')).toContainText('隔离浏览器夹具中的正文');
  await expect(page.locator('.deep-read-prompt-btn')).toContainText('Copy deep-read prompt');
  expect(await page.evaluate(() => (window as Window & { __VTA_LANG__?: string }).__VTA_LANG__)).toBe('en');

  const copyRaw = page.locator('.quick-copy-btn:not(.deep-read-prompt-btn):not(.share-summary-btn)').first();
  await copyRaw.click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(
    '/view/browser-fixture-view?raw=calibrated&lang=en',
  );

  const summaryShare = page.locator('.share-summary-btn');
  await summaryShare.click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(
    'Summary and proofread: http://127.0.0.1:',
  );
  const summaryClipboard = await page.evaluate(() => navigator.clipboard.readText());
  expect(summaryClipboard).toContain('/view/browser-fixture-view?lang=en');
  expect(summaryClipboard).toContain('这是原页面模板显示的样例总结。');

  const promptButton = page.locator('.deep-read-prompt-btn');
  await expect(promptButton).not.toHaveClass(/copied/);
  await promptButton.click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain(
    '请读取下面 URL 的播客校对稿全文',
  );
  const promptClipboard = await page.evaluate(() => navigator.clipboard.readText());
  expect(promptClipboard).toContain('/view/browser-fixture-view?raw=calibrated&lang=en');

  const pageExport = await page.request.get(
    `${baseURL}/view/browser-fixture-view?page=calibrated&lang=en`,
  );
  const pageBytes = await pageExport.body();
  expect(pageExport.status()).toBe(200);
  const pageHtmlBytes = pageBytes.toString('utf8');
  expect(pageHtmlBytes).toContain('<html lang="en">');
  expect(pageHtmlBytes).toContain('property="og:locale" content="en"');
  expect(pageHtmlBytes).toContain('隔离浏览器夹具中的正文');
  const rawExport = await page.request.get(
    `${baseURL}/view/browser-fixture-view?raw=calibrated&lang=en`,
  );
  expect((await rawExport.body()).toString('utf8')).toContain('隔离浏览器夹具中的正文');
  const invalidEmpty = await page.request.get(`${baseURL}/view/browser-fixture-view?lang=`);
  const invalidLanguage = await page.request.get(`${baseURL}/view/browser-fixture-view?lang=fr`);
  expect(invalidEmpty.status()).toBe(400);
  expect(invalidLanguage.status()).toBe(400);
  const englishCatalog = await page.request.get(`${baseURL}/i18n.js?lang=en`);
  expect(await englishCatalog.text()).toContain('window.__VTA_LANG__ = "en"');

  await page.setViewportSize({ width: 375, height: 812 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const screenshotPath = resolve(process.cwd(), '../data/vta-share-i18n-261023-mobile.png');
  mkdirSync(dirname(screenshotPath), { recursive: true });
  await page.screenshot({ path: screenshotPath, fullPage: true });
  await page.setViewportSize({ width: 1280, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

  await page.getByRole('link', { name: '中文' }).click();
  await expect(page).toHaveURL(/source=share&lang=zh-CN$/);
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.locator('#calibrated-content-block')).toContainText('隔离浏览器夹具中的正文');
});

test('public share toolbar stays clear of long titles on desktop and mobile', async ({ page }) => {
  mkdirSync(resolve(process.cwd(), '../data/vta-language-toolbar-261023'), { recursive: true });
  for (const viewport of [{ name: 'desktop', width: 1280 }, { name: 'mobile', width: 375 }]) {
    await page.setViewportSize({ width: viewport.width, height: 900 });
    await page.goto('/view/browser-layout-overflow?source=share');
    const toolbar = page.locator('.header-actions');
    await expect(toolbar).toBeVisible();
    const controls = await page.locator('.public-language-switch, #ownerMenu, #theme-toggle').evaluateAll((items) =>
      items.map((item) => { const { left, right, top, bottom } = item.getBoundingClientRect(); return { left, right, top, bottom }; }),
    );
    expect(controls).toHaveLength(3);
    expect(controls[0].left >= 0 && controls[2].right <= viewport.width).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(controls[1].left).toBeGreaterThanOrEqual(controls[0].right);
    expect(controls[2].left).toBeGreaterThanOrEqual(controls[1].right);
    expect(controls[0].top).toBe(controls[1].top);
    expect(controls[0].top).toBe(controls[2].top);
    const toolbarBox = await toolbar.boundingBox();
    const title = page.getByRole('heading', { level: 1 });
    await expect(title).toBeVisible();
    const titleBox = await title.boundingBox();
    expect(toolbarBox).not.toBeNull();
    expect(titleBox!.y).toBeGreaterThanOrEqual(toolbarBox!.y + toolbarBox!.height);
    await expect(page.getByRole('link', { name: '中文' })).toHaveAttribute('aria-current', 'page');
    await expect(page.getByRole('link', { name: 'English' })).toHaveAttribute('href', /source=share&lang=en$/);
    const screenshotBase = resolve(process.cwd(), `../data/vta-language-toolbar-261023/${viewport.name}`);
    await page.screenshot({ path: `${screenshotBase}-closed.png`, fullPage: true });
    const ownerMenu = page.locator('#ownerMenu');
    await ownerMenu.locator('summary').click();
    const ownerPanel = ownerMenu.locator('.owner-menu-panel');
    await expect(ownerPanel).toBeVisible();
    await expect(ownerPanel.locator('.site-nav-link')).toHaveCount(2);
    await expect(ownerPanel.locator('.public-language-switch')).toHaveCount(0);
    const panelBox = await ownerPanel.boundingBox();
    expect(panelBox?.x).toBeGreaterThanOrEqual(0);
    expect(panelBox!.x + panelBox!.width).toBeLessThanOrEqual(viewport.width);
    await page.screenshot({ path: `${screenshotBase}-open.png`, fullPage: true });
    await ownerMenu.locator('summary').click();
    const originalTheme = await page.locator('html').getAttribute('data-theme');
    await page.locator('#theme-toggle').click();
    await expect(page.locator('html')).not.toHaveAttribute('data-theme', originalTheme ?? 'dark');
    await page.locator('#theme-toggle').click();
    await expect(page.locator('html')).toHaveAttribute('data-theme', originalTheme ?? 'dark');
    await page.getByRole('link', { name: 'English' }).click();
    await expect(page).toHaveURL(/source=share&lang=en$/);
    await expect(page.locator('html')).toHaveAttribute('lang', 'en');
    expect(await page.evaluate(() => { const toolbar = document.querySelector('.header-actions')!.getBoundingClientRect(); const title = document.querySelector('h1')!.getBoundingClientRect(); return title.top >= toolbar.bottom && toolbar.right <= innerWidth && document.documentElement.scrollWidth <= innerWidth; })).toBe(true);
  }
});

test('history processing and failed badges use the active catalog', async ({ page, request }) => {
  await setLanguage(request, 'en');
  await page.goto('/static/history.html');
  await page.locator('#apiKeyInput').fill('browser-fixture-token');
  await page.locator('#historyQueryBtn').click();
  await expect(page.locator('.task-status-badge.status-processing')).toHaveText('Processing');
  await expect(page.locator('.task-status-badge.status-failed')).toHaveText('Failed');

  await setLanguage(request, 'zh-CN');
  await page.reload();
  await page.locator('#apiKeyInput').fill('browser-fixture-token');
  await page.locator('#historyQueryBtn').click();
  await expect(page.locator('.task-status-badge.status-processing')).toHaveText('处理中');
  await expect(page.locator('.task-status-badge.status-failed')).toHaveText('失败');
});

test('public interrupted view formats created_at and interrupted_at in the same configured timezone (#459)', async ({ page }) => {
  const scratch = mkdtempSync(join(tmpdir(), 'vta-interrupted-view-'));
  try {
    const scriptPath = join(scratch, 'render_interrupted.py');
    const htmlPath = join(scratch, 'interrupted.html');
    writeFileSync(
      scriptPath,
      [
        'import importlib.util',
        'import sys',
        'from pathlib import Path',
        'from unittest.mock import patch',
        'import commentjson',
        'from fastapi import FastAPI',
        'from fastapi.testclient import TestClient',
        'repo_root = Path(sys.argv[1])',
        'work_dir = Path(sys.argv[2])',
        'out_path = Path(sys.argv[3])',
        'sys.path.insert(0, str(repo_root / "src"))',
        'with (repo_root / "config" / "config.example.jsonc").open(encoding="utf-8") as fh:',
        '    cfg = commentjson.load(fh)',
        'cfg["language"] = "zh-CN"',
        'cfg["web"]["timezone"] = "Asia/Shanghai"',
        '_logger_py = repo_root / "src" / "video_transcript_api" / "utils" / "logging" / "logger.py"',
        '_spec = importlib.util.spec_from_file_location("video_transcript_api.utils.logging.logger", _logger_py)',
        '_logger_mod = importlib.util.module_from_spec(_spec)',
        '_spec.loader.exec_module(_logger_mod)',
        '_logger_mod._config_cache = cfg',
        'sys.modules["video_transcript_api.utils.logging.logger"] = _logger_mod',
        'from video_transcript_api.api.routes import views as views_mod',
        '(work_dir / "llm_calibrated.txt").write_text("中断前已生成的正文内容", encoding="utf-8")',
        'payload = {',
        '    "status": "interrupted",',
        '    "title": "公开中断页时区回归示例",',
        '    "platform": "youtube",',
        '    "url": "https://example.com/interrupted-tz",',
        '    "created_at": "2026-06-01 16:05:00",',
        '    "interrupted_at": "2026-06-01T16:20:00+00:00",',
        '    "interrupted_reason": "service restarted",',
        '    "cache_dir": str(work_dir),',
        '    "transcript": "中断前已生成的正文内容",',
        '    "transcript_source": "calibrated",',
        '    "summary": None,',
        '    "summary_state": "failed",',
        '    "llm_config": {},',
        '}',
        'app = FastAPI()',
        'app.include_router(views_mod.router)',
        'with patch.object(views_mod.ViewTokenResolver, "get_view_data_by_token", return_value=payload):',
        '    resp = TestClient(app).get("/view/vt-interrupted-e2e")',
        'assert resp.status_code == 200, resp.status_code',
        'out_path.write_text(resp.text, encoding="utf-8")',
      ].join('\n'),
      'utf-8',
    );
    execFileSync(join(REPO_ROOT, '.venv', 'bin', 'python'), [scriptPath, REPO_ROOT, scratch, htmlPath], {
      cwd: REPO_ROOT,
      env: { ...process.env, PYTHONSAFEPATH: '1', VTA_BUSY_LOCK_PATH: 'disabled' },
    });
    const renderedHtml = readFileSync(htmlPath, 'utf-8');

    await page.route('**/view/vt-interrupted-e2e', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'text/html; charset=utf-8',
        body: renderedHtml,
      });
    });

    await page.goto('/view/vt-interrupted-e2e');
    await expect(page.locator('#interrupted-banner')).toBeVisible();
    await expect(page.locator('.header')).toContainText('2026年06月02日 00:05 (UTC+8)');
    await expect(page.locator('#interrupted-banner .interrupted-at')).toContainText('2026年06月02日 00:20 (UTC+8)');
    await expect(page.locator('body')).not.toContainText('2026-06-01T16:20:00');
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
});
