import { spawn, type ChildProcess } from 'node:child_process';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';

// Real producer -> immutable generation sidecar -> ArtifactStore read ->
// ViewTokenResolver -> transcript.html served over HTTP for real Chromium.
// Kept self-contained so shared browser fixture infrastructure stays untouched.
const PYTHON_SERVER = String.raw`
import sys, os, json, signal, mimetypes
from pathlib import Path

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "src"))

import importlib.util
_logger_py = ROOT / "src" / "video_transcript_api" / "utils" / "logging" / "logger.py"
_spec = importlib.util.spec_from_file_location("video_transcript_api.utils.logging.logger", _logger_py)
_logger_mod = importlib.util.module_from_spec(_spec)
sys.modules["video_transcript_api.utils.logging.logger"] = _logger_mod
_spec.loader.exec_module(_logger_mod)
_logger_mod._config_cache = {}

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from jinja2 import Environment, FileSystemLoader, select_autoescape

from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from video_transcript_api.i18n import ui_language_scope, web_catalog_script, validate_language
from video_transcript_api.utils.rendering.i18n_jinja import install_i18n

import tempfile
tmp_ctx = tempfile.TemporaryDirectory(prefix="vta-prov-e2e-")
tmp = Path(tmp_ctx.name)
cm = CacheManager(cache_dir=str(tmp / "cache"), db_path=str(tmp / "cache.db"))

STATIC_DIR = ROOT / "src" / "web" / "static"
TEMPLATES = Environment(
    loader=FileSystemLoader(str(ROOT / "src" / "web" / "templates")),
    autoescape=select_autoescape(["html", "xml"]),
)
TEMPLATES.globals["asset_v"] = "e2e"
install_i18n(TEMPLATES)


def make_entry(platform, media_id, extra, *, with_llm=False, use_speaker=False, transcript_type="capswriter"):
    body = "Provenance fixture transcript body."
    cm.save_cache(
        platform=platform,
        url=f"https://example.com/{platform}/{media_id}",
        media_id=media_id,
        use_speaker_recognition=use_speaker,
        transcript_data=body,
        transcript_type=transcript_type,
        title=f"Title {media_id}",
        author="Author",
        description="",
        extra_json_data=extra,
    )
    task = cm.create_task(
        url=f"https://example.com/{platform}/{media_id}",
        platform=platform,
        media_id=media_id,
        use_speaker_recognition=use_speaker,
    )
    cm.update_task_status(task["task_id"], "success", platform=platform, media_id=media_id)
    if with_llm:
        cm.update_task_llm_config(task["task_id"], {
            "calibrate_model": "fixture-cal-model",
            "summary_model": "fixture-sum-model",
        })
    return task["view_token"]


tokens = {
    "biliAiLlm": make_entry("bilibili", "BVprovAI1", {
        "segments": [{"start_time": 0, "end_time": 1, "text": "cue"}],
        "source": "bilibili_wbi", "subtitle_is_ai": True, "subtitle_lan": "zh-CN",
    }, with_llm=True),
    "biliAiNoLlm": make_entry("bilibili", "BVprovAI2", {
        "source": "bilibili_wbi", "subtitle_is_ai": True, "subtitle_lan": "zh-CN",
    }),
    "ytSubNoLlm": make_entry("youtube", "ytprovsub1", {"source": "youtube_subtitle"}),
    "legacyNoLlm": make_entry("bilibili", "BVlegacy1", {
        "segments": [{"start_time": 0, "end_time": 1, "text": "legacy cue"}],
    }),
    "legacyWithLlm": make_entry("youtube", "ytlegacy2", None, with_llm=True),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        if route.startswith("/view/"):
            token = route.removeprefix("/view/")
            qs = parse_qs(parsed.query)
            try:
                lang = validate_language(qs["lang"][0]) if "lang" in qs else "zh-CN"
            except ValueError:
                self.send_body(400, "bad lang", "text/plain")
                return
            view_data = ViewTokenResolver(cm).get_view_data_by_token(token)
            if not view_data or view_data.get("status") != "success":
                self.send_body(404, "not found", "text/plain")
                return
            with ui_language_scope(lang):
                html = TEMPLATES.get_template("transcript.html").render(
                    **view_data,
                    request=None,
                    view_token=token,
                    summary_html="<p>Fixture summary</p>",
                    calibrated_html=f"<p>{view_data.get('transcript', '')}</p>",
                    stats={"original_length": 30, "calibrated_length": 30, "summary_length": 10},
                    deep_read_prompt_presets=[],
                    share_card=None,
                    og_image_url=None,
                    page_title=view_data.get("title") or "Fixture",
                    ui_language=lang,
                    language_switch_zh=f"/view/{token}?lang=zh-CN",
                    language_switch_en=f"/view/{token}?lang=en",
                )
            self.send_body(200, html, "text/html; charset=utf-8")
            return
        if route == "/i18n.js":
            lang = parse_qs(parsed.query).get("lang", ["zh-CN"])[0]
            self.send_body(200, web_catalog_script(lang), "application/javascript; charset=utf-8")
            return
        if route == "/favicon.ico":
            self.send_body(204, b"", "image/x-icon")
            return
        if route.startswith("/static/"):
            asset = (STATIC_DIR / route.removeprefix("/static/")).resolve()
            if asset.is_relative_to(STATIC_DIR.resolve()) and asset.is_file():
                ctype = (mimetypes.guess_type(str(asset))[0] or "application/octet-stream") + "; charset=utf-8"
                self.send_body(200, asset.read_bytes(), ctype)
                return
        self.send_body(404, "not found", "text/plain")


def shutdown(*_args):
    sys.exit(0)

signal.signal(signal.SIGTERM, shutdown)
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
try:
    print("FIXTURE_JSON=" + json.dumps({"port": server.server_address[1], "tokens": tokens}), flush=True)
    server.serve_forever()
finally:
    cm.close()
    tmp_ctx.cleanup()
`;

const REPO_ROOT = path.resolve(__dirname, '../..');
const browserErrors = new WeakMap<Page, string[]>();
let serverProc: ChildProcess;
let serverOrigin = '';
let tokens: Record<string, string> = {};

test.beforeAll(async () => {
  serverProc = spawn('uv', ['run', '--frozen', 'python', '-u', '-c', PYTHON_SERVER], {
    cwd: REPO_ROOT,
    env: { ...process.env, PYTHONPATH: path.join(REPO_ROOT, 'src') },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  await new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('provenance fixture server startup timeout')), 45_000);
    let buffer = '';
    const onData = (chunk: Buffer) => {
      buffer += chunk.toString('utf-8');
      let newlineIndex: number;
      while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, newlineIndex);
        buffer = buffer.slice(newlineIndex + 1);
        if (line.startsWith('FIXTURE_JSON=')) {
          clearTimeout(timer);
          const payload = JSON.parse(line.slice('FIXTURE_JSON='.length));
          serverOrigin = `http://127.0.0.1:${payload.port}`;
          tokens = payload.tokens;
          resolve();
          return;
        }
      }
    };
    serverProc.stdout?.on('data', onData);
    serverProc.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`provenance fixture server exited early: ${code}`));
    });
  });
});

test.afterAll(() => {
  if (serverProc && !serverProc.killed) serverProc.kill('SIGTERM');
});

test.beforeEach(async ({ page }) => {
  const errors: string[] = [];
  browserErrors.set(page, errors);
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('requestfailed', (r) => errors.push(`request failed: ${r.url()}`));
  page.on('response', (r) => { if (r.status() >= 400) errors.push(`HTTP ${r.status()}: ${r.url()}`); });
});

test.afterEach(async ({ page }) => {
  expect(browserErrors.get(page)).toEqual([]);
});

test('Bilibili AI subtitle provenance leads the grid and switches language', async ({ page }) => {
  await page.goto(`${serverOrigin}/view/${tokens.biliAiLlm}`);
  const details = page.locator('details.llm-config-details');
  await expect(details).toBeVisible();
  await expect(details).not.toHaveAttribute('open', '');
  await details.locator('summary').click();
  await expect(details).toHaveAttribute('open', '');

  const items = details.locator('.llm-config-grid .config-item');
  await expect(items).toHaveCount(3);
  await expect(items.nth(0).locator('.config-key')).toHaveText('转录信源');
  await expect(items.nth(0).locator('.config-value')).toHaveText('B 站 AI 字幕');
  await expect(items.nth(1)).toContainText('fixture-cal-model');
  await expect(page.locator('body')).not.toContainText('bilibili_wbi');

  await page.locator('.public-language-switch a[lang="en"]').click();
  await expect(page).toHaveURL(/lang=en/);
  await details.locator('summary').click();
  await expect(details.locator('.config-item').nth(0).locator('.config-key')).toHaveText('Transcript Source');
  await expect(details.locator('.config-item').nth(0).locator('.config-value')).toHaveText('Bilibili AI Subtitles');
});

test('without llm_config provenance still renders the processing info fold', async ({ page }) => {
  await page.goto(`${serverOrigin}/view/${tokens.biliAiNoLlm}`);
  const details = page.locator('details.llm-config-details');
  await expect(details).toBeVisible();
  await details.locator('summary').click();
  await expect(details.locator('.config-item')).toHaveCount(1);
  await expect(details.locator('.config-item .config-value')).toHaveText('B 站 AI 字幕');

  await page.goto(`${serverOrigin}/view/${tokens.ytSubNoLlm}`);
  await expect(details).toBeVisible();
  await details.locator('summary').click();
  await expect(details.locator('.config-item .config-value')).toHaveText('YouTube 字幕');
  await page.goto(`${serverOrigin}/view/${tokens.ytSubNoLlm}?lang=en`);
  await details.locator('summary').click();
  await expect(details.locator('.config-item .config-value')).toHaveText('YouTube Subtitles');
});

test('indistinguishable legacy cache hides the provenance row', async ({ page }) => {
  await page.goto(`${serverOrigin}/view/${tokens.legacyNoLlm}`);
  await expect(page.locator('details.llm-config-details')).toHaveCount(0);

  await page.goto(`${serverOrigin}/view/${tokens.legacyWithLlm}`);
  const details = page.locator('details.llm-config-details');
  await expect(details).toBeVisible();
  await details.locator('summary').click();
  await expect(details.locator('.config-item')).toHaveCount(2);
  await expect(details).not.toContainText('转录信源');
  await expect(details).not.toContainText('Transcript Source');
});
