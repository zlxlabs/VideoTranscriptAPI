import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import { resetBackend } from '../reset-backend';

const REPO_ROOT = resolve(process.cwd(), '..');
const baseURL = process.env.VTA_BROWSER_PORT
  ? `http://127.0.0.1:${process.env.VTA_BROWSER_PORT}`
  : '';
const browserErrors = new WeakMap<Page, string[]>();
const expectedHttpErrors = new WeakMap<Page, { method: string; path: string; status: number; observed: boolean; consoleSeen: boolean }[]>();
const expectedRequestFails = new WeakMap<Page, { method: string; path: string; observed: boolean; consoleSeen: boolean }[]>();

function expectHttpError(page: Page, method: string, path: string, status: number): void {
  expectedHttpErrors.get(page)?.push({ method, path, status, observed: false, consoleSeen: false });
}

function expectRequestFail(page: Page, method: string, path: string): void {
  expectedRequestFails.get(page)?.push({ method, path, observed: false, consoleSeen: false });
}

function observeBrowser(page: Page): void {
  const errors: string[] = [];
  browserErrors.set(page, errors);
  expectedHttpErrors.set(page, []);
  expectedRequestFails.set(page, []);
  page.on('console', (message) => {
    if (message.type() === 'error') {
      const status = Number(message.text().match(/status of (\d+)/)?.[1]);
      const location = message.location().url;
      const path = location ? new URL(location).pathname : '';
      const httpMatch = (expectedHttpErrors.get(page) ?? []).find(
        (item) => !item.consoleSeen && item.path === path && item.status === status,
      );
      if (httpMatch) {
        httpMatch.consoleSeen = true;
        return;
      }
      const failMatch = message.text().includes('ERR_FAILED')
        ? (expectedRequestFails.get(page) ?? []).find((item) => !item.consoleSeen)
        : undefined;
      if (failMatch) {
        failMatch.consoleSeen = true;
        return;
      }
      errors.push(`console: ${message.text()}`);
    }
  });
  page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));
  page.on('requestfailed', (request) => {
    const path = new URL(request.url()).pathname;
    const match = (expectedRequestFails.get(page) ?? []).find(
      (item) => !item.observed && item.method === request.method() && item.path === path,
    );
    if (match) {
      match.observed = true;
    } else {
      errors.push(`request failed: ${request.method()} ${request.url()} (${request.failure()?.errorText})`);
    }
  });
  page.on('response', (response) => {
    if (response.status() >= 400) {
      const request = response.request();
      const path = new URL(response.url()).pathname;
      const match = (expectedHttpErrors.get(page) ?? []).find(
        (item) => !item.observed && item.method === request.method() && item.path === path && item.status === response.status(),
      );
      if (match) {
        match.observed = true;
      } else {
        errors.push(`HTTP ${response.status()}: ${request.method()} ${response.url()}`);
      }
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
    expect(expectedHttpErrors.get(observedPage)?.every((item) => item.observed)).toBe(true);
    expect(expectedRequestFails.get(observedPage)?.every((item) => item.observed)).toBe(true);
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
    processing_options: {
      calibrate: true,
      summarize: true,
      chapters: true,
    },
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
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'share', { configurable: true, value: () => { (window as unknown as { shareSheetOpened: boolean }).shareSheetOpened = true; return Promise.resolve(); } });
  });
  await page.locator('.share-summary-btn').click();
  await expectA7s(page, 'summary_shared', { method: 'copy' });
  await expect(page.locator('.share-summary-btn')).toHaveClass(/copied/);
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain('/view/browser-fixture-view?lang=');
  expect(await page.evaluate(() => 'shareSheetOpened' in window)).toBe(false);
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

test('copy summary ends with the card overview, not the summary opening', async ({ page }) => {
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.goto('/view/browser-fixture-view-og');
  await page.evaluate(() => { Object.defineProperty(navigator, 'share', { configurable: true, value: undefined }); });
  await page.locator('.share-summary-btn').click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain('/view/browser-fixture-view-og');
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied.trimEnd().endsWith('Fixture structured overview paragraph.')).toBe(true);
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

const REAL_E2E_WEBHOOK_A = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=e2e-alpha-999';
const REAL_E2E_WEBHOOK_B = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=e2e-beta-888';
const REAL_E2E_TOKEN_A = 'tok-e2e-user-a-0001';
const REAL_E2E_TOKEN_B = 'tok-e2e-user-b-0002';

const REAL_FASTAPI_HARNESS_PY = `
import datetime
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import uuid
from pathlib import Path

import commentjson
import uvicorn
from fastapi import Depends, FastAPI, Header, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

repo_root = Path(sys.argv[1])
run_dir = Path(sys.argv[2])
sys.path.insert(0, str(repo_root / "src"))

with (repo_root / "config" / "config.example.jsonc").open(encoding="utf-8") as fh:
    cfg = commentjson.load(fh)
cfg["language"] = "zh-CN"
cfg["web"]["timezone"] = "Asia/Shanghai"
_logger_py = repo_root / "src" / "video_transcript_api" / "utils" / "logging" / "logger.py"
_spec = importlib.util.spec_from_file_location("video_transcript_api.utils.logging.logger", _logger_py)
_logger_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_logger_mod)
_logger_mod._config_cache = cfg
sys.modules["video_transcript_api.utils.logging.logger"] = _logger_mod

from video_transcript_api.api.context import ApiError, install_api_error_handlers
from video_transcript_api.api.processing_options import normalize_processing_options
from video_transcript_api.api.routes import audit
from video_transcript_api.api.services.request_models import TranscribeRequest
from video_transcript_api.api.services.transcription import TranscribeResponse, verify_token
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.i18n import web_catalog_script
from video_transcript_api.utils.logging.audit_logger import AuditLogger

al = AuditLogger(db_path=str(run_dir / "audit.db"))
cache = CacheManager(str(run_dir / "cache"))
audit.audit_logger = al
audit.get_cache_manager = lambda: cache

WEBHOOK_A = ${JSON.stringify(REAL_E2E_WEBHOOK_A)}
WEBHOOK_B = ${JSON.stringify(REAL_E2E_WEBHOOK_B)}
USERS = {
    ${JSON.stringify(REAL_E2E_TOKEN_A)}: {"user_id": "user-a", "api_key": ${JSON.stringify(REAL_E2E_TOKEN_A)}},
    ${JSON.stringify(REAL_E2E_TOKEN_B)}: {"user_id": "user-b", "api_key": ${JSON.stringify(REAL_E2E_TOKEN_B)}},
}

def seed():
    rows = [
        (USERS[${JSON.stringify(REAL_E2E_TOKEN_A)}], "t-before", "前一日任务", WEBHOOK_A, "2026-06-01 15:55:00"),
        (USERS[${JSON.stringify(REAL_E2E_TOKEN_A)}], "t-shanghai-a", "跨零点搜索目标", WEBHOOK_A, "2026-06-01 16:05:00"),
        (USERS[${JSON.stringify(REAL_E2E_TOKEN_A)}], "t-shanghai-b", "跨零点搜索目标", WEBHOOK_B, "2026-06-01 16:10:00"),
        (USERS[${JSON.stringify(REAL_E2E_TOKEN_B)}], "t-user-b", "用户B任务", WEBHOOK_A, "2026-06-01 16:05:00"),
    ]
    conn = sqlite3.connect(al.db_path)
    try:
        for user, tid, title, hook, ts in rows:
            masked = al._mask_api_key(user["api_key"])
            conn.execute(
                "INSERT INTO api_audit_logs (api_key_masked, user_id, endpoint, video_url, task_id, wechat_webhook, request_time, status_code) "
                "VALUES (?, ?, '/api/transcribe', ?, ?, ?, ?, 202)",
                (masked, user["user_id"], f"https://example.com/{tid}", tid, hook, ts),
            )
        conn.commit()
    finally:
        conn.close()
    for user, tid, title, _hook, _ts in rows:
        al.archive_task_snapshot({
            "task_id": tid,
            "view_token": f"vt-{tid}",
            "platform": "youtube",
            "title": title,
            "author": "E2E Channel",
            "status": "success",
            "submitted_by": user["user_id"],
        })

    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    for idx, (label, title, ts) in enumerate([
        ("up-before", "前一日上传样本", "2026-06-01 15:55:00"),
        ("up-shanghai", "上海零点上传样本", "2026-06-01 16:05:00"),
    ]):
        intent = cache.register_local_upload(
            owner_user_id="user-a",
            idempotency_key=f"{now_ms + idx}-{uuid.uuid4()}",
            retention="never",
            intent_metadata={"filename": f"{label}.mp3", "title": title},
        )
        accepted = cache.accept_local_upload(
            intent["upload_id"],
            media_id=f"upload_{label}",
            task_id=f"task-{label}",
            filename=f"{label}.mp3",
            title=title,
            source_url=None,
            request_metadata={"filename": f"{label}.mp3", "title": title},
            media_path=str(run_dir / f"{label}.mp3"),
            byte_size=64,
            sha256="b" * 64,
        )
        with cache._get_cursor() as cursor:
            cursor.execute(
                "UPDATE task_status SET status = 'success', created_at = ?, completed_at = ? WHERE task_id = ?",
                (ts, ts, accepted["root_task_id"]),
            )

seed()

app = FastAPI()
install_api_error_handlers(app)

async def _verify(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise ApiError(401, "authorization_token_invalid")
    user = USERS.get(authorization.split(" ", 1)[1].strip())
    if not user:
        raise ApiError(401, "authorization_token_invalid")
    return user

app.dependency_overrides[verify_token] = _verify
app.include_router(audit.router)

@app.post("/api/transcribe")
async def real_transcribe(body: TranscribeRequest, _user: dict = Depends(_verify)):
    normalized = normalize_processing_options(body.processing_options)
    return TranscribeResponse(
        code=202,
        message="ok",
        data={
            "task_id": "real-e2e-task",
            "view_token": "vt-real-e2e",
            "processing_options": normalized,
        },
    )

@app.get("/api/uploads/capabilities")
async def upload_caps(_user: dict = Depends(_verify)):
    return {"enabled": False, "default_retention": "30d", "retention_options": ["30d"], "limits": {}}

@app.get("/i18n.js")
async def i18n_js():
    return Response(content=web_catalog_script("zh-CN"), media_type="application/javascript; charset=utf-8")

@app.get("/sw.js")
async def sw_js():
    return Response(
        content=(repo_root / "src" / "web" / "static" / "sw.js").read_text(encoding="utf-8"),
        media_type="application/javascript; charset=utf-8",
    )

@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)

@app.get("/add_task_by_web")
async def add_task():
    return HTMLResponse((repo_root / "src" / "web" / "static" / "index.html").read_text(encoding="utf-8"))

app.mount("/static", StaticFiles(directory=str(repo_root / "src" / "web" / "static")), name="static")

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
sock.listen(128)

print(f"REAL_API_READY http://127.0.0.1:{port}", flush=True)
uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")).run(sockets=[sock])
`;

test.describe('real FastAPI + Chromium cross-boundary regression (#422, #438, #440, #441, #459)', () => {
  let serverProc: ChildProcessWithoutNullStreams;
  let serverDir: string;
  let realApiURL = '';

  test.beforeAll(async () => {
    serverDir = mkdtempSync(join(tmpdir(), 'vta-real-fe-e2e-'));
    const scriptPath = join(serverDir, 'server.py');
    writeFileSync(scriptPath, REAL_FASTAPI_HARNESS_PY, 'utf-8');
    const python = join(REPO_ROOT, '.venv', 'bin', 'python');
    let output = '';
    realApiURL = await new Promise<string>((resolveReady, rejectReady) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          rejectReady(new Error(`real FastAPI server timed out:\n${output}`));
        }
      }, 20_000);
      serverProc = spawn(python, [scriptPath, REPO_ROOT, serverDir], {
        cwd: REPO_ROOT,
        env: {
          PATH: process.env.PATH ?? '/usr/bin:/bin',
          HOME: process.env.HOME ?? '/tmp',
          PYTHONSAFEPATH: '1',
          PYTHONUNBUFFERED: '1',
          VTA_BUSY_LOCK_PATH: 'disabled',
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      serverProc.stdout.on('data', (chunk: Buffer) => {
        output += chunk.toString('utf-8');
        const match = output.match(/REAL_API_READY (http:\/\/127\.0\.0\.1:\d+)/);
        if (match && !settled) {
          settled = true;
          clearTimeout(timer);
          resolveReady(match[1]);
        }
      });
      serverProc.stderr.on('data', (chunk: Buffer) => { output += chunk.toString('utf-8'); });
      serverProc.once('exit', (code) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          rejectReady(new Error(`real FastAPI server exited (${code}):\n${output}`));
        }
      });
    });
    for (let i = 0; i < 40; i += 1) {
      try {
        const res = await fetch(`${realApiURL}/i18n.js`);
        if (res.ok) break;
      } catch {}
      await new Promise((r) => setTimeout(r, 100));
    }
  });

  test.afterAll(async () => {
    serverProc?.kill('SIGTERM');
    if (serverDir) rmSync(serverDir, { recursive: true, force: true });
  });

  test('URL submission sends explicit processing_options bytes accepted by real FastAPI /api/transcribe (#440)', async ({ page }) => {
    await page.goto(`${realApiURL}/add_task_by_web`);
    await page.locator('#advanced-toggle').click();
    await page.locator('#bearer-token').fill(REAL_E2E_TOKEN_A);
    await page.locator('#transcription-options-toggle').click();
    await page.locator('#calibrate-option').uncheck();
    await page.locator('#summarize-option').uncheck();
    await page.locator('#share-content').fill('https://www.youtube.com/watch?v=realopt1234');
    await expect(page.locator('.url-option').first()).toBeVisible();

    const reqPromise = page.waitForRequest(
      (req) => req.url().endsWith('/api/transcribe') && req.method() === 'POST',
    );
    const resPromise = page.waitForResponse(
      (res) => res.url().endsWith('/api/transcribe') && res.request().method() === 'POST',
    );
    await page.locator('#submit-btn').click();
    const [req, res] = await Promise.all([reqPromise, resPromise]);

    expect(JSON.parse(req.postData() ?? '{}')).toEqual({
      url: 'https://www.youtube.com/watch?v=realopt1234',
      use_speaker_recognition: false,
      processing_options: { calibrate: false, summarize: false, chapters: false },
    });
    expect(res.status()).toBe(200);
    expect((await res.json()).data.processing_options).toEqual({
      calibrate: false,
      summarize: false,
      infer_speaker_names: true,
      chapters: false,
    });
    await expect(page.locator('#status-content')).toContainText('任务提交成功！');
  });

  test('history preserves webhook across search without URL leak, keeps aliases across reload, isolates users, and filters/displays Asia/Shanghai dates (#422, #438, #459)', async ({ page }) => {
    // Force colliding display masks while preserving the real server's user scope.
    await page.route('**/api/audit/{history*,filter-options}', async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      body.data.api_key_masked = 'same-mask';
      await route.fulfill({ response, json: body });
    });
    await page.goto(`${realApiURL}/static/history.html`);
    await page.locator('#apiKeyInput').fill(REAL_E2E_TOKEN_A);
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator('#filterBar')).toBeVisible();

    // Save webhook alias and confirm it persists across full page reload in dropdown + list
    await page.locator('#aliasToggle').click();
    await page.locator(`.alias-input[data-url="${REAL_E2E_WEBHOOK_A}"]`).fill('研发通知群');
    await page.locator('#aliasPanel button').click();
    await expect(page.locator(`#filterWebhook option[value="${REAL_E2E_WEBHOOK_A}"]`)).toHaveText('研发通知群');
    await expect(page.locator('.task-row[data-vt="vt-t-shanghai-a"] .task-webhook')).toHaveText('研发通知群');

    await page.reload();
    await expect(page.locator('#filterBar')).toBeVisible();
    await expect(page.locator(`#filterWebhook option[value="${REAL_E2E_WEBHOOK_A}"]`)).toHaveText('研发通知群');
    await expect(page.locator('.task-row[data-vt="vt-t-shanghai-a"] .task-webhook')).toHaveText('研发通知群');

    // Select webhook + search term: actual GET /api/audit/history includes both, URL hides secret webhook
    const matchingHistoryRequests: string[] = [];
    const onSearchRequest = (req: import('@playwright/test').Request) => {
      const u = new URL(req.url());
      if (req.method() === 'GET' && u.pathname === '/api/audit/history' && u.searchParams.get('q') === '跨零点搜索目标') {
        matchingHistoryRequests.push(req.url());
      }
    };
    page.on('request', onSearchRequest);
    try {
      await page.locator('#filterWebhook').selectOption(REAL_E2E_WEBHOOK_A);
      await page.locator('#filterQ').fill('跨零点搜索目标');
      const searchReqPromise = page.waitForRequest((req) => {
        const u = new URL(req.url());
        return req.method() === 'GET' && u.pathname === '/api/audit/history' && u.searchParams.get('q') === '跨零点搜索目标';
      });
      const searchResPromise = page.waitForResponse((res) => {
        const u = new URL(res.url());
        return res.request().method() === 'GET'
          && u.pathname === '/api/audit/history'
          && u.searchParams.get('q') === '跨零点搜索目标';
      });
      await page.locator('.filter-actions .btn-primary').click();
      const [searchReq, searchRes] = await Promise.all([searchReqPromise, searchResPromise]);
      expect(searchRes.status()).toBe(200);
      const searchUrl = new URL(searchReq.url());
      expect(searchUrl.searchParams.get('webhook')).toBe(REAL_E2E_WEBHOOK_A);
      expect(searchUrl.searchParams.get('q')).toBe('跨零点搜索目标');
      await expect(page.locator('#filterWebhook')).toHaveValue(REAL_E2E_WEBHOOK_A);
      expect(page.url()).not.toContain('webhook');
      expect(page.url()).not.toContain('e2e-alpha-999');
      await expect(page.locator('.task-row')).toHaveCount(1);
      await expect(page.locator('.task-row[data-vt="vt-t-shanghai-a"] .task-time')).toHaveText('2026-06-02 00:05');
      // Ensure clicking Search cancelled the pending 500ms #filterQ debounce timer.
      await page.waitForTimeout(650);
      expect(matchingHistoryRequests).toHaveLength(1);
    } finally {
      page.off('request', onSearchRequest);
    }

    // Asia/Shanghai calendar date filtering for both URL and upload sources
    const resetResPromise = page.waitForResponse((res) => {
      const u = new URL(res.url());
      return res.request().method() === 'GET'
        && u.pathname === '/api/audit/history'
        && u.searchParams.get('source') === 'url'
        && u.searchParams.get('status') === 'success'
        && !u.searchParams.has('start_date')
        && !u.searchParams.has('end_date')
        && !u.searchParams.has('webhook')
        && !u.searchParams.has('platform')
        && !u.searchParams.has('author')
        && !u.searchParams.has('q');
    });
    await page.locator('.filter-actions .btn-ghost').click();
    const resetRes = await resetResPromise;
    expect(resetRes.status()).toBe(200);
    await expect(page.locator('#filterWebhook')).toHaveValue('');
    await expect(page.locator('.task-row[data-vt="vt-t-before"]')).toBeVisible();
    await page.locator('#filterStartDate').fill('2026-06-02');
    await page.locator('#filterEndDate').fill('2026-06-02');
    await page.locator('.filter-actions .btn-primary').click();
    await expect(page.locator('.task-row[data-vt="vt-t-shanghai-a"]')).toBeVisible();
    await expect(page.locator('.task-row[data-vt="vt-t-before"]')).toHaveCount(0);
    await expect(page.locator('.task-row[data-vt="vt-t-shanghai-a"] .task-time')).toHaveText('2026-06-02 00:05');

    await page.locator('#filterSource').selectOption('upload');
    await expect(page.locator('.task-row')).toHaveCount(1);
    await expect(page.locator('.task-row .task-title')).toHaveText('上海零点上传样本');
    await expect(page.locator('.task-row .task-time')).toHaveText('2026-06-02 00:05');

    // Switch authenticated user -> webhook selection cleared and User A's alias bucket is not reused
    await page.locator('#apiKeyInput').fill(REAL_E2E_TOKEN_B);
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator('.task-row[data-vt="vt-t-user-b"]')).toBeVisible();
    await expect(page.locator('#filterWebhook')).toHaveValue('');
    await expect(page.locator(`#filterWebhook option[value="${REAL_E2E_WEBHOOK_A}"]`)).not.toHaveText('研发通知群');
    await expect(page.locator('.task-row[data-vt="vt-t-user-b"] .task-webhook')).not.toHaveText('研发通知群');
    const aliasKeys = await page.evaluate(() => Object.keys(localStorage).filter(k => k.startsWith('vta_webhook_alias_')));
    expect(aliasKeys).toHaveLength(1);
    expect(aliasKeys[0]).toMatch(/^vta_webhook_alias_[0-9a-f]{16}$/);
  });

  test('history migrates legacy webhook aliases to the authenticated scope', async ({ page }) => {
    const hook = REAL_E2E_WEBHOOK_A;
    await page.route('**/api/audit/{history*,filter-options}', async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      body.data.api_key_masked = 'same-mask';
      await route.fulfill({ response, json: body });
    });
    await page.goto(`${realApiURL}/static/history.html`);
    await page.evaluate(([url]) => localStorage.setItem('vta_webhook_alias_same-mask', JSON.stringify({ [url]: 'Legacy alias' })), [hook]);
    await page.locator('#apiKeyInput').fill(REAL_E2E_TOKEN_A);
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator(`#filterWebhook option[value="${hook}"]`)).toHaveText('Legacy alias');
    const keys = await page.evaluate(() => Object.keys(localStorage).filter(k => k.startsWith('vta_webhook_alias_')));
    expect(keys).toHaveLength(1);
    expect(keys[0]).toMatch(/^vta_webhook_alias_[0-9a-f]{16}$/);
    await page.locator('#apiKeyInput').fill(REAL_E2E_TOKEN_B);
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator('.task-row[data-vt="vt-t-user-b"]')).toBeVisible();
    await expect(page.locator(`#filterWebhook option[value="${hook}"]`)).not.toHaveText('Legacy alias');
  });

  test('history removes processing option, normalizes legacy ?status=processing, and classifies 403/400/network errors (#441)', async ({ page }) => {
    const historyStatuses: Array<string | null> = [];
    page.on('request', (req) => {
      const u = new URL(req.url());
      if (u.pathname === '/api/audit/history') historyStatuses.push(u.searchParams.get('status'));
    });

    await page.goto(`${realApiURL}/static/history.html?status=processing&read=unread`);
    await page.locator('#apiKeyInput').fill(REAL_E2E_TOKEN_A);
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator('#filterBar')).toBeVisible();
    await expect(page.locator('#filterStatus option[value="processing"]')).toHaveCount(0);
    await expect(page.locator('#filterNotice')).toBeVisible();
    await expect(page.locator('#filterNotice')).toContainText('处理中');
    await expect(page.locator('#filterRead')).toHaveValue('unread');
    expect(historyStatuses).not.toContain('processing');
    expect(historyStatuses).toContain('all');
    expect(page.url()).not.toContain('status=processing');
    expect(page.url()).toContain('read=unread');

    // 403 permission error
    await page.route('**/api/audit/history*', async (route) => {
      expectHttpError(page, 'GET', '/api/audit/history', 403);
      await route.fulfill({
        status: 403,
        contentType: 'application/json; charset=utf-8',
        body: JSON.stringify({ detail: '无权访问该资源', error_code: 'task_access_denied' }),
      });
    });
    await page.locator('.filter-actions .btn-primary').click();
    await expect(page.locator('#listArea')).toContainText('无权访问');
    await expect(page.locator('#listArea')).not.toContainText('网络错误');
    await expect(page.locator('#apiKeyInput')).toHaveValue(REAL_E2E_TOKEN_A);

    // 400 parameter error
    await page.unroute('**/api/audit/history*');
    await page.route('**/api/audit/history*', async (route) => {
      expectHttpError(page, 'GET', '/api/audit/history', 400);
      await route.fulfill({
        status: 400,
        contentType: 'application/json; charset=utf-8',
        body: JSON.stringify({ detail: 'source 仅支持 upload 或 url', error_code: 'invalid_history_source' }),
      });
    });
    await page.locator('.filter-actions .btn-primary').click();
    await expect(page.locator('#listArea')).toContainText('查询参数无效');
    await expect(page.locator('#listArea')).toContainText('source 仅支持 upload 或 url');
    await expect(page.locator('#listArea')).not.toContainText('网络错误');

    // Genuine network error
    await page.unroute('**/api/audit/history*');
    await page.route('**/api/audit/history*', async (route) => {
      expectRequestFail(page, 'GET', '/api/audit/history');
      await route.abort('failed');
    });
    await page.locator('.filter-actions .btn-primary').click();
    await expect(page.locator('#listArea')).toContainText('网络错误');
  });
});
