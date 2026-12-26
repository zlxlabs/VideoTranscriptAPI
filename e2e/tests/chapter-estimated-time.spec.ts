import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { expect, test } from '@playwright/test';

// Serve the real /view response from a seeded cache; the browser server
// supplies the same static assets without its synthetic transcript context.
const renderFixture = `
import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from video_transcript_api.api.routes import views
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint

root = Path(sys.argv[1])
cache = CacheManager(str(root / "cache"))
views.cache_manager = cache
url = "https://youtu.be/chapter-time"
media_id = "chapter-time"
task = cache.create_task(url, platform="youtube", media_id=media_id)
cache.update_task_status(task["task_id"], "success", platform="youtube", media_id=media_id)

dialogs = [
    {"text": (title + " filler text to separate chapter anchors in the viewport. ") * 100,
     "speaker": "Speaker 1", "start_time": start, "end_time": start + 30,
     "time_estimated": estimated}
    for title, start, estimated in [("Opening", 0, False), ("Legacy", 65, True), ("Current", 135, True)]
]
stored = cache.save_cache("youtube", url, media_id, False, dialogs, "funasr", title="Chapter time fixture")
chapter_file = cache.cache_dir / stored["files_loc"]
for name, payload in {
    "llm_processed.json": {"dialogs": dialogs},
    "llm_status.json": {"calibration_status": "full", "chapters_status": "generated"},
    "llm_chapters.json": {
        "source": {"kind": "dialogs", "fingerprint": compute_notes_anchor_fingerprint(dialogs)},
        "chapters": [
            {"index": 0, "title": "Legacy", "start_seg": 1, "end_seg": 1, "start_time": None, "end_time": None},
            {"index": 1, "title": "Current", "start_seg": 2, "end_seg": 2, "start_time": 135,
             "end_time": 165, "time_estimated": True},
        ],
    },
}.items():
    (chapter_file / name).write_text(json.dumps(payload), encoding="utf-8")
(chapter_file / "llm_calibrated.txt").write_text("Calibrated transcript", encoding="utf-8")

path = "/view/" + task["view_token"]
app = FastAPI()
app.include_router(views.router)
with TestClient(app) as client:
    response = client.get(path)
    response.raise_for_status()
(root / "response.json").write_text(json.dumps({"path": path, "html": response.text}), encoding="utf-8")
cache.close()
`;

test('estimated chapter times, including legacy nulls, display and jump in Chromium', async ({ page }) => {
  const directory = mkdtempSync(join(tmpdir(), 'vta-chapter-time-'));
  let fixture: { path: string; html: string };
  try {
    const config = join(directory, 'config.jsonc');
    writeFileSync(config, JSON.stringify({ language: 'en', llm: {}, web: {} }));
    execFileSync('uv', ['run', 'python', '-c', renderFixture, directory], {
      cwd: resolve('..'),
      env: { ...process.env, PYTHONPATH: resolve('../src'), VTAPI_CONFIG: config },
    });
    fixture = JSON.parse(readFileSync(join(directory, 'response.json'), 'utf8'));
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }

  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  await page.setViewportSize({ width: 1720, height: 800 });
  await page.route(`**${fixture.path}`, route => route.fulfill({ contentType: 'text/html', body: fixture.html }));
  await page.goto(fixture.path);
  const toc = page.locator('#floating-toc');
  await toc.hover();
  await page.locator('#toc-pin-btn').click();

  for (const [index, title, time] of [[0, 'Legacy', '~01:05'], [1, 'Current', '~02:15']] as const) {
    const anchor = page.locator(`#chapter-anchor-${index}`);
    const row = toc.locator(`.toc-chapter-main[data-chapter-index="${index}"]`);
    await expect(row.locator('.toc-chapter-title')).toHaveText(title);
    await expect(row.locator('.toc-chapter-time')).toHaveText(time);
    await expect(anchor.locator('.chapter-anchor-time')).toHaveText(time);
    await expect(anchor).not.toBeInViewport();
    await row.click();
    await expect(anchor).toBeInViewport();
  }
  expect(errors).toEqual([]);
});
