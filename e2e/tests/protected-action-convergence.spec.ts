import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

import { expect, test, type Page } from '@playwright/test';

const REPO_ROOT = resolve(process.cwd(), '..');
const VIEW_TOKEN = 'browser-fixture-view';

type ProducerPayload = {
  status: number;
  body: Record<string, any>;
};

type ConvergenceFixtures = {
  initialHtml: string;
  convergedHtml: string;
  alreadyExists: ProducerPayload;
  coalesced: ProducerPayload & { inflightTaskId: string };
  businessError400: ProducerPayload;
};

const FIXTURE_GENERATOR_PY = `
import json
import queue
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

repo_root = Path(sys.argv[1])
view_token = sys.argv[2]
out_path = Path(sys.argv[3])
sys.path.insert(0, str(repo_root / "src"))

from video_transcript_api.api import context as api_context
from video_transcript_api.api.context import (
    get_deep_read_prompt_presets,
    install_api_error_handlers,
)
from video_transcript_api.api.routes import tasks as tasks_route
from video_transcript_api.api.services.transcription import verify_token
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.i18n import ui_language_scope
from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint
from video_transcript_api.transcriber.segments import normalize_segments
from video_transcript_api.utils.busy_lock import configure_busy_lock
from video_transcript_api.utils.llm_status import ChaptersStatus, NotesStatus
from video_transcript_api.utils.rendering.i18n_jinja import install_i18n

templates = Environment(
    loader=FileSystemLoader(repo_root / "src" / "web" / "templates"),
    autoescape=select_autoescape(["html", "xml"]),
)
templates.globals["asset_v"] = "browser-test"
install_i18n(templates)

base_context = {
    "request": None,
    "view_token": view_token,
    "title": "详细笔记收敛浏览器回归示例",
    "platform": "YouTube",
    "url": "https://www.youtube.com/watch?v=convergence",
    "status": "success",
    "created_at": "2026-12-12T12:00:00",
    "summary_html": "<p>示例内容总结。</p>",
    "summary_state": "generated",
    "calibrated_html": "<p>示例校对文稿正文。</p>",
    "calibrated_text": "示例校对文稿正文。",
    "stats": {
        "original_length": 120,
        "calibrated_length": 120,
        "summary_length": 20,
        "chapters_status": "generated",
    },
    "chapters_data": json.dumps(
        [
            {"title": "第一章 开场", "start_time": 10},
            {"title": "第二章 深入分析", "start_time": 185},
        ],
        ensure_ascii=False,
    ),
    "deep_read_prompt_presets": get_deep_read_prompt_presets({"web": {}}),
    "page_title": "详细笔记收敛浏览器回归示例",
    "ui_language": "zh-CN",
    "language_switch_zh": f"/view/{view_token}?lang=zh-CN",
    "language_switch_en": f"/view/{view_token}?lang=en",
}

with ui_language_scope("zh-CN"):
    initial_html = templates.get_template("transcript.html").render(**base_context)
    converged_html = templates.get_template("transcript.html").render(
        **base_context,
        notes_html="<h3>第一章 开场</h3><p>已收敛的详细笔记正文</p>",
    )

def run_backend_scenarios():
    configure_busy_lock()
    with tempfile.TemporaryDirectory(prefix="vta-e2e-convergence-") as tmp:
        cache = CacheManager(str(Path(tmp) / "cache"))
        llm_queue = queue.Queue(maxsize=10)
        registry = api_context._InflightTaskRegistry({"transcription": 4, "llm": 4})
        api_context.get_llm_queue = lambda: llm_queue
        api_context.get_inflight_registry = lambda: registry
        tasks_route.cache_manager = cache
        tasks_route.audit_logger = MagicMock()
        user_manager = MagicMock()
        user_manager.check_permission.return_value = True
        tasks_route.user_manager = user_manager
        tasks_route.check_view_token_ownership = MagicMock(return_value=True)

        app = FastAPI()
        install_api_error_handlers(app)
        app.include_router(tasks_route.router)
        app.dependency_overrides[verify_token] = lambda: {
            "user_id": "owner-1",
            "api_key": "sk-owner",
            "wechat_webhook": None,
        }
        client = TestClient(app)

        def seed(media_id, *, transcript="source transcript", notes_status=None, with_chapters=True):
            task = cache.create_task(
                url=f"https://example.com/{media_id}",
                platform="youtube",
                media_id=media_id,
                submitted_by="owner-1",
            )
            timeline = {"segments": [
                {"text": "Opening", "start": 0, "end": 10},
                {"text": "Analysis", "start": 10, "end": 20},
            ]} if with_chapters else None
            generation = cache.save_cache(
                platform="youtube",
                url=f"https://example.com/{media_id}",
                media_id=media_id,
                use_speaker_recognition=False,
                transcript_data=transcript,
                extra_json_data=timeline,
                transcript_type="capswriter",
                title=media_id,
                author="Owner",
                description="Desc",
            )["files_loc"]
            if with_chapters:
                cache.save_llm_result(
                    platform="youtube",
                    media_id=media_id,
                    use_speaker_recognition=False,
                    expected_files_loc=generation,
                    llm_type="chapters",
                    content={
                        "format_version": "v1",
                        "source": {
                            "kind": "segments",
                            "segment_count": len(timeline["segments"]),
                            "fingerprint": compute_notes_anchor_fingerprint(normalize_segments(timeline)),
                        },
                        "chapters": [{"title": "Ch1", "gist": "Gist", "start_seg": 0, "end_seg": 1}],
                    },
                )
                cache.save_llm_status(
                    platform="youtube",
                    media_id=media_id,
                    use_speaker_recognition=False,
                    expected_files_loc=generation,
                    chapters_status=ChaptersStatus.GENERATED,
                    notes_status=notes_status,
                )
            if notes_status == NotesStatus.GENERATED:
                cache.save_llm_result(
                    platform="youtube",
                    media_id=media_id,
                    use_speaker_recognition=False,
                    expected_files_loc=generation,
                    llm_type="notes",
                    content="existing notes",
                )
            return task["view_token"]

        try:
            ready_token = seed("media-ready", notes_status=NotesStatus.GENERATED)
            ready_resp = client.post("/api/generate_notes", json={"view_token": ready_token})

            inflight_token = seed("media-inflight", notes_status=None)
            first_inflight = client.post("/api/generate_notes", json={"view_token": inflight_token})
            assert first_inflight.status_code == 200, first_inflight.text
            assert first_inflight.json().get("code") == 202, first_inflight.text
            inflight_task_id = first_inflight.json().get("data", {}).get("task_id", "")
            coalesced_resp = client.post("/api/generate_notes", json={"view_token": inflight_token})

            missing_transcript_token = seed("media-missing-transcript", transcript="", with_chapters=False)
            err400_resp = client.post("/api/generate_notes", json={"view_token": missing_transcript_token})

            return {
                "alreadyExists": {"status": ready_resp.status_code, "body": ready_resp.json()},
                "coalesced": {
                    "status": coalesced_resp.status_code,
                    "body": coalesced_resp.json(),
                    "inflightTaskId": inflight_task_id,
                },
                "businessError400": {"status": err400_resp.status_code, "body": err400_resp.json()},
            }
        finally:
            cache.close()

scenarios = run_backend_scenarios()
out_path.write_text(
    json.dumps(
        {
            "initialHtml": initial_html,
            "convergedHtml": converged_html,
            **scenarios,
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
`;

let fixtures: ConvergenceFixtures;

test.beforeAll(() => {
  const python = join(REPO_ROOT, '.venv', 'bin', 'python');
  const scratchDir = mkdtempSync(join(tmpdir(), 'vta-e2e-cfg-'));
  const configPath = join(scratchDir, 'config.json');
  const outPath = join(scratchDir, 'fixtures.json');
  writeFileSync(
    configPath,
    JSON.stringify({
      language: 'zh-CN',
      log: { file: join(scratchDir, 'app.log') },
      storage: { cache_dir: join(scratchDir, 'cache') },
    }),
    'utf-8',
  );
  try {
    execFileSync(python, ['-c', FIXTURE_GENERATOR_PY, REPO_ROOT, VIEW_TOKEN, outPath], {
      cwd: REPO_ROOT,
      env: { ...process.env, VTAPI_CONFIG: configPath, VTA_BUSY_LOCK_PATH: 'disabled' },
      encoding: 'utf-8',
      maxBuffer: 10 * 1024 * 1024,
    });
    fixtures = JSON.parse(readFileSync(outPath, 'utf-8')) as ConvergenceFixtures;
  } finally {
    rmSync(scratchDir, { recursive: true, force: true });
  }
});

async function seedAuthToken(page: Page): Promise<void> {
  await page.evaluate(() => {
    const authStorage = (window as any).VideoTranscriptAuthStorage;
    if (!authStorage || authStorage.writeAuthToken('browser-fixture-token') === false) {
      throw new Error('Failed to seed auth token via VideoTranscriptAuthStorage');
    }
  });
}

test('generate_notes already_exists converges with reload and never flashes skeleton or HTTP 400', async ({ page }) => {
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  const taskPollRequests: string[] = [];
  let viewRequestCount = 0;

  page.on('pageerror', (error) => pageErrors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text());
  });

  await page.route(`**/view/${VIEW_TOKEN}`, async (route) => {
    viewRequestCount += 1;
    await route.fulfill({
      status: 200,
      contentType: 'text/html; charset=utf-8',
      body: viewRequestCount === 1 ? fixtures.initialHtml : fixtures.convergedHtml,
    });
  });
  await page.route('**/api/generate_notes', async (route) => {
    await route.fulfill({
      status: fixtures.alreadyExists.status,
      contentType: 'application/json; charset=utf-8',
      body: JSON.stringify(fixtures.alreadyExists.body),
    });
  });
  await page.route('**/api/task/*', async (route) => {
    taskPollRequests.push(route.request().url());
    await route.abort();
  });

  await page.goto(`/view/${VIEW_TOKEN}`);
  await seedAuthToken(page);
  await expect(page.locator('#generateNotesBtn')).toBeVisible();

  await page.evaluate(() => {
    (window as any).__observedSkeleton = false;
    (window as any).__observedError = false;
    const observer = new MutationObserver(() => {
      if (document.querySelector('.notes-generation-skeleton')) {
        (window as any).__observedSkeleton = true;
      }
      if (document.querySelector('.recalibrate-error')) {
        (window as any).__observedError = true;
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
  });

  const reloadPromise = page.waitForNavigation({ waitUntil: 'load', timeout: 5_000 });
  await page.locator('#generateNotesBtn').click();

  await expect(page.locator('#generateNotesArea .recalibrate-done')).toHaveText('处理完成，正在刷新...');
  expect(await page.evaluate(() => (window as any).__observedSkeleton)).toBe(false);
  expect(await page.evaluate(() => (window as any).__observedError)).toBe(false);

  await reloadPromise;
  await expect(page.locator('#notes-section')).toBeVisible();
  await expect(page.locator('#notes-content-block')).toContainText('已收敛的详细笔记正文');
  await expect(page.locator('body')).not.toContainText('POST HTTP 400');
  expect(viewRequestCount).toBe(2);
  expect(taskPollRequests).toEqual([]);
  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
});

test('generate_notes coalesced in-flight response attaches polling until success and reloads', async ({ page }) => {
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  const polledPaths: string[] = [];
  let viewRequestCount = 0;

  page.on('pageerror', (error) => pageErrors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text());
  });

  await page.route(`**/view/${VIEW_TOKEN}`, async (route) => {
    viewRequestCount += 1;
    await route.fulfill({
      status: 200,
      contentType: 'text/html; charset=utf-8',
      body: viewRequestCount === 1 ? fixtures.initialHtml : fixtures.convergedHtml,
    });
  });
  await page.route('**/api/generate_notes', async (route) => {
    await route.fulfill({
      status: fixtures.coalesced.status,
      contentType: 'application/json; charset=utf-8',
      body: JSON.stringify(fixtures.coalesced.body),
    });
  });
  await page.route('**/api/task/*', async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    polledPaths.push(pathname);
    if (polledPaths.length === 1) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json; charset=utf-8',
        body: JSON.stringify({
          code: 200,
          message: '任务处理中',
          data: {
            task_id: fixtures.coalesced.inflightTaskId,
            status: 'processing',
            progress: { done: 1, total: 2 },
          },
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json; charset=utf-8',
      body: JSON.stringify({
        code: 200,
        message: '任务已完成',
        data: {
          task_id: fixtures.coalesced.inflightTaskId,
          status: 'success',
        },
      }),
    });
  });

  await page.goto(`/view/${VIEW_TOKEN}`);
  await seedAuthToken(page);
  await expect(page.locator('#generateNotesBtn')).toBeVisible();

  const reloadPromise = page.waitForNavigation({ waitUntil: 'load', timeout: 10_000 });
  await page.locator('#generateNotesBtn').click();

  await expect(page.locator('.notes-generation-skeleton')).toBeVisible();
  await expect(page.locator('#notesGenerationProgress')).toContainText('详细笔记生成中 1/2 章');

  await reloadPromise;
  await expect(page.locator('#notes-section')).toBeVisible();
  await expect(page.locator('#notes-content-block')).toContainText('已收敛的详细笔记正文');
  expect(polledPaths).toEqual([
    `/api/task/${fixtures.coalesced.inflightTaskId}`,
    `/api/task/${fixtures.coalesced.inflightTaskId}`,
  ]);
  expect(viewRequestCount).toBe(2);
  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
});

test('generate_notes real HTTP 400 surfaces server detail instead of raw POST HTTP 400', async ({ page }) => {
  const pageErrors: string[] = [];
  let viewRequestCount = 0;

  page.on('pageerror', (error) => pageErrors.push(error.message));

  await page.route(`**/view/${VIEW_TOKEN}`, async (route) => {
    viewRequestCount += 1;
    await route.fulfill({
      status: 200,
      contentType: 'text/html; charset=utf-8',
      body: fixtures.initialHtml,
    });
  });
  await page.route('**/api/generate_notes', async (route) => {
    await route.fulfill({
      status: fixtures.businessError400.status,
      contentType: 'application/json; charset=utf-8',
      body: JSON.stringify(fixtures.businessError400.body),
    });
  });

  await page.goto(`/view/${VIEW_TOKEN}`);
  await seedAuthToken(page);
  await expect(page.locator('#generateNotesBtn')).toBeVisible();

  await page.locator('#generateNotesBtn').click();

  const errorBanner = page.locator('#generateNotesArea .recalibrate-error');
  await expect(errorBanner).toBeVisible();
  await expect(errorBanner).toHaveText(fixtures.businessError400.body.detail);
  await expect(errorBanner).not.toContainText('POST HTTP 400');
  await expect(page.locator('#generateNotesBtn')).toBeEnabled();
  expect(viewRequestCount).toBe(1);
  expect(pageErrors).toEqual([]);
});
