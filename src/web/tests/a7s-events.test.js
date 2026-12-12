import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { installI18n } from './install-i18n.js';

const read = (path) => readFileSync(path, 'utf8');
const app = read('src/web/static/js/app.js');
const transcript = read('src/web/templates/transcript.html');
const history = read('src/web/static/history.html');
const base = read('src/web/templates/base.html');
const helperStart = base.indexOf('function trackA7sEvent');
const trackingHelper = base.slice(helperStart, base.indexOf('/**', helperStart));
const copyStart = base.indexOf('<script>', base.indexOf('<!-- 通用剪贴板复制脚本')) + 8;
const copyScript = base.slice(copyStart, base.indexOf('</script>', copyStart));
const shareStart = transcript.indexOf('<script>', transcript.indexOf('{% if view_token and summary_html %}')) + 8;
const shareScript = transcript.slice(shareStart, transcript.indexOf('</script>', shareStart))
  .replace("{{ (title or t('web.viewer.transcript_title'))|tojson }}", '"title"')
  .replace('{{ (url|default(""))|tojson }}', '""')
  .replace('{{ view_token|tojson }}', '"secret"')
  .replace('{{ ui_language }}', 'en');
let dom;
afterEach(() => { dom?.window.close(); vi.restoreAllMocks(); });

async function indexPage(search = '') {
  dom = new JSDOM(read('src/web/static/index.html'), { url: `https://vta.test/add_task_by_web${search}`, runScripts: 'outside-only' });
  const w = dom.window;
  w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  w.HTMLElement.prototype.scrollIntoView = () => {};
  w.TextEncoder = TextEncoder;
  w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ enabled: true, limits: { max_file_mib: 100 } }) }));
  w.eval(read('src/web/static/js/auth-storage.js'));
  w.VideoTranscriptAuthStorage.writeAuthToken('secret-token', { remember: true });
  installI18n(w);
  w.eval(app);
  w.eval(read('src/web/static/js/pwa-share.js'));
  w.eval(read('src/web/static/pwa.js'));
  await new Promise(resolve => w.addEventListener('DOMContentLoaded', resolve, { once: true }));
  return w;
}

describe('A7s business events', () => {
  it.each([['', 'url'], ['?url=https%3A%2F%2Fexample.com%2Fvideo', 'share_target']])('reports only accepted URL tasks, source %s', async (search, source) => {
    const w = await indexPage(search);
    w.a7s = vi.fn();
    const input = w.document.getElementById('share-content');
    if (!search) {
      input.value = 'https://example.com/video';
      input.dispatchEvent(new w.Event('input', { bubbles: true }));
    }
    w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ code: 202, data: { task_id: 'id', view_token: 'secret-view' } }) }));
    await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).toHaveBeenCalledWith('task_submitted', { source, speaker_recognition: false });
    expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/secret|example/);
  });

  it('consumes share provenance once and clears it when the input is edited or mode changes', async () => {
    const search = '?url=https%3A%2F%2Fexample.com%2Fvideo';
    for (const change of ['submit', 'edit', 'mode']) {
      const w = await indexPage(search);
      w.a7s = vi.fn();
      w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ code: 202, data: { task_id: 'id', view_token: 'v' } }) }));
      const input = w.document.getElementById('share-content');
      if (change === 'submit') {
        await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
        expect(w.a7s).toHaveBeenLastCalledWith('task_submitted', { source: 'share_target', speaker_recognition: false });
      } else if (change === 'mode') {
        w.document.getElementById('mode-tab-upload').click();
        w.document.getElementById('mode-tab-url').click();
      } else {
        input.value = 'https://example.com/other';
        input.dispatchEvent(new w.Event('input', { bubbles: true }));
      }
      input.value = 'https://example.com/video';
      input.dispatchEvent(new w.Event('input', { bubbles: true }));
      await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
      expect(w.a7s).toHaveBeenLastCalledWith('task_submitted', { source: 'url', speaker_recognition: false });
      w.close();
    }
    const w = await indexPage('?url=https%3A%2F%2Fexample.com%2Fvideo');
    w.a7s = vi.fn();
    let resolve;
    w.fetch = vi.fn(() => new Promise(done => { resolve = done; }));
    const pending = w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
    const input = w.document.getElementById('share-content');
    input.value = 'https://example.com/other';
    input.dispatchEvent(new w.Event('input', { bubbles: true }));
    resolve({ ok: true, json: async () => ({ code: 202, data: { task_id: 'id', view_token: 'v' } }) });
    await pending;
    expect(w.a7s).toHaveBeenCalledWith('task_submitted', { source: 'share_target', speaker_recognition: false });
  });

  it('records history opening only when the popup is allowed', () => {
    dom = new JSDOM('<div id="row"><span class="read-dot"></span></div>', { url: 'https://vta.test/', runScripts: 'outside-only' });
    const w = dom.window;
    w.a7s = vi.fn();
    w.open = vi.fn().mockReturnValueOnce(null).mockReturnValueOnce({});
    w.eval('function markRead() {} function updateUnreadBadgeFromDOM() {}');
    const helper = history.indexOf('function trackA7sEvent');
    w.eval(history.slice(helper, history.indexOf('// ===================== 状态', helper)));
    const start = history.indexOf('function openTask(');
    w.eval(history.slice(start, history.indexOf('// ===================== 摘要预览', start)));
    const row = w.document.getElementById('row');
    w.openTask('secret', row);
    expect(w.a7s).not.toHaveBeenCalled();
    w.openTask('secret', row);
    expect(w.a7s).toHaveBeenCalledWith('transcript_opened', { from: 'history' });
  });

  it('records valid exports after dispatch and excludes cancelled or invalid links', async () => {
    dom = new JSDOM('<div class="export-links-content"><a href="/view/secret?raw=notes">export</a></div>', { url: 'https://vta.test/', runScripts: 'outside-only' });
    const w = dom.window;
    w.a7s = vi.fn();
    w.eval(trackingHelper);
    const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
    w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
    const link = w.document.querySelector('a');
    link.addEventListener('click', event => event.preventDefault(), { capture: true, once: true });
    link.click();
    await Promise.resolve();
    expect(w.a7s).not.toHaveBeenCalled();
    link.parentElement.addEventListener('click', event => event.preventDefault(), { once: true });
    link.click();
    await Promise.resolve();
    expect(w.a7s).not.toHaveBeenCalled();
    w.addEventListener('click', event => event.preventDefault(), { once: true });
    link.click();
    await Promise.resolve();
    expect(w.a7s).not.toHaveBeenCalled();
    for (const href of ['', 'http://[', 'javascript:alert(1)']) {
      link.setAttribute('href', href);
      link.click();
      await Promise.resolve();
      expect(w.a7s).not.toHaveBeenCalled();
    }
    link.setAttribute('href', '/view/secret?raw=notes');
    link.click();
    expect(w.a7s).not.toHaveBeenCalled();
    await Promise.resolve();
    expect(w.a7s).toHaveBeenCalledWith('export_clicked', { format: 'raw', kind: 'notes' });
  });

  it('does not report failed tasks and tolerates missing or throwing analytics', async () => {
    const w = await indexPage();
    const input = w.document.getElementById('share-content');
    input.value = 'https://example.com/video';
    input.dispatchEvent(new w.Event('input', { bubbles: true }));
    w.a7s = vi.fn(() => { throw new Error('blocked'); });
    w.fetch = vi.fn(async () => ({ ok: false, status: 400, json: async () => ({ message: 'failed' }) }));
    await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).not.toHaveBeenCalled();
    w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ code: 202, data: { task_id: 'id', view_token: 'v' } }) }));
    await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).toHaveBeenCalledOnce();
    delete w.a7s;
    expect(() => w.eval("trackA7sEvent('test', {})")).not.toThrow();
  });

  it('reports accepted upload only after a successful POST', async () => {
    const w = await indexPage();
    w.a7s = vi.fn();
    await w.checkUploadCapabilities();
    w.selectUploadFile(new w.File(['audio'], 'private.mp3', { type: 'audio/mp3' }));
    w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ state: 'accepted', task_id: 'id', upload_id: 'private', view_token: 'secret' }) }));
    await w.submitUploadForm(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).toHaveBeenCalledWith('local_upload_submitted', { speaker_recognition: false });
    expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/private|secret/);
    w.a7s.mockClear();
    w.selectUploadFile(new w.File(['audio'], 'private.mp3', { type: 'audio/mp3' }));
    w.fetch = vi.fn(async () => ({ ok: false, status: 400, json: async () => ({ message: 'rejected' }) }));
    await w.submitUploadForm(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).not.toHaveBeenCalled();
  });

  it.each(['recalibrate', 'resummarize'])('reports %s only after acceptance', (action) => {
    dom = new JSDOM(`<!doctype html><div id="protectedActionAuthStatus"></div>
      <dialog id="protectedActionAuthDialog"><form id="protectedActionAuthForm"></form>
      <input id="protectedActionTokenInput"><button id="protectedActionAuthCancel"></button></dialog>
      <button id="protectedActionAuthChange"></button><button id="protectedActionAuthClear"></button>
      <span id="${action}Area"><button id="${action}Btn" data-protected-action="${action}"></button></span>`,
      { url: 'https://vta.test/view/secret', runScripts: 'outside-only' });
    const w = dom.window;
    installI18n(w);
    w.a7s = vi.fn();
    w.eval(trackingHelper);
    w.VideoTranscriptAuthStorage = Object.fromEntries(['readAuthToken', 'snapshotAuthToken', 'buildAuthHeaders', 'clearAuthTokenIfMatch', 'writeAuthToken', 'clearAuthToken'].map(key => [key, vi.fn()]));
    let callbacks;
    w.VideoTranscriptProtectedAction = { createProtectedActionController: () => ({
      runProtectedAction: (_name, _token, cb) => { callbacks = cb; return new Promise(() => {}); }
    }) };
    const marker = transcript.indexOf('<script src="/static/js/transcript-protected-action.js');
    const start = transcript.indexOf('<script>', marker) + 8;
    w.eval(transcript.slice(start, transcript.indexOf('</script>', start)).replace('{{ view_token|tojson }}', '"secret"'));
    w.document.getElementById(`${action}Btn`).click();
    expect(w.a7s).not.toHaveBeenCalled();
    callbacks.onAccepted({ data: { task_id: 'private' } });
    expect(w.a7s).toHaveBeenCalledWith('reprocess_triggered', { action });
    expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/secret|private/);
  });

  it('reports real button copies and shares, never unrelated clipboard calls', async () => {
    dom = new JSDOM(`<!doctype html>
      <button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"><span class="quick-copy-action">copy</span></button>
      <button class="quick-copy-btn" data-path="/view/secret?page=calibrated"><span class="quick-copy-action">copy</span></button>
      <button class="quick-copy-btn deep-read-prompt-btn" data-path="/view/secret?raw=calibrated" data-template='"read {url}"'><span class="quick-copy-action">copy</span></button>
      <button class="share-summary-btn"><span class="quick-copy-action">share</span></button>
      <button class="copy-content-btn" data-copy-target="summary-content-block">copy</button><div id="summary-content-block"><p>private summary</p></div>
      <button class="copy-content-btn" data-copy-target="calibrated-content-block">copy</button><div id="calibrated-content-block">private text</div>
      <button class="copy-content-btn" data-copy-target="notes-content-block">copy</button><div id="notes-content-block">private notes</div>`,
      { url: 'https://vta.test/view/secret', runScripts: 'outside-only' });
    const w = dom.window;
    installI18n(w);
    w.a7s = vi.fn();
    Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: vi.fn(() => Promise.resolve()) } });
    w.eval(copyScript);
    w.eval(shareScript);
    await new Promise(resolve => w.addEventListener('DOMContentLoaded', resolve, { once: true }));
    await new Promise(resolve => w.copyTextToClipboard('unrelated', resolve));
    expect(w.a7s).not.toHaveBeenCalled();
    for (const button of w.document.querySelectorAll('button')) {
      button.click();
      await Promise.resolve();
    }
    const calls = w.a7s.mock.calls.map(([name, props]) => [name, JSON.parse(JSON.stringify(props))]);
    expect(calls).toEqual([
      ['content_copied', { target: 'raw_url' }],
      ['content_copied', { target: 'html_url' }],
      ['content_copied', { target: 'deep_read_prompt' }],
      ['summary_shared', { method: 'copy' }],
      ['content_copied', { target: 'summary' }],
      ['content_copied', { target: 'calibrated' }],
      ['content_copied', { target: 'notes' }],
    ]);
    await new Promise(resolve => w.copyTextToClipboard('unrelated again', resolve));
    expect(w.a7s).toHaveBeenCalledTimes(7);
    expect(JSON.stringify(calls)).not.toMatch(/secret|private/);
  });

  it('reports native sharing only on success and copy only after a successful fallback', async () => {
    for (const [result, copyOk] of [['resolve', true], ['abort', true], ['error', true], ['error', false]]) {
      dom = new JSDOM('<button class="share-summary-btn"><span class="quick-copy-action">share</span></button>',
        { url: 'https://vta.test/', runScripts: 'outside-only' });
      const w = dom.window;
      installI18n(w);
      w.a7s = vi.fn();
      w.document.execCommand = vi.fn(() => false);
      w.console.warn = vi.fn();
      Object.defineProperty(w.navigator, 'share', { value: vi.fn(() => result === 'resolve'
        ? Promise.resolve() : Promise.reject(new w.DOMException('denied', result === 'abort' ? 'AbortError' : 'NotAllowedError'))) });
      Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: vi.fn(() => copyOk ? Promise.resolve() : Promise.reject(Error('denied'))) } });
      w.eval(copyScript);
      w.eval(shareScript);
      await new Promise(resolve => w.addEventListener('DOMContentLoaded', resolve, { once: true }));
      w.document.querySelector('.share-summary-btn').click();
      for (let i = 0; i < 4; i++) await Promise.resolve();
      if (result === 'resolve') {
        expect(w.a7s).toHaveBeenCalledWith('summary_shared', { method: 'web_share' });
        expect(w.navigator.clipboard.writeText).not.toHaveBeenCalled();
      } else if (result === 'error' && copyOk) {
        expect(w.a7s).toHaveBeenCalledWith('summary_shared', { method: 'copy' });
      } else {
        expect(w.a7s).not.toHaveBeenCalled();
      }
      if (result === 'abort') expect(w.navigator.clipboard.writeText).not.toHaveBeenCalled();
      w.close();
    }
  });

  it('reports clipboard failures via callback or warning without success events', async () => {
    for (const [clipboard, fallback] of [['rejected', false], ['missing', false], ['rejected', true]]) {
      dom = new JSDOM('<button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"><span class="quick-copy-action">copy</span></button><button class="share-summary-btn"><span class="quick-copy-action">share</span></button>',
        { url: 'https://vta.test/', runScripts: 'outside-only' });
      const w = dom.window;
      installI18n(w);
      w.a7s = vi.fn();
      w.console.warn = vi.fn();
      w.document.execCommand = vi.fn(() => fallback);
      if (clipboard === 'rejected') {
        Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: () => Promise.reject(new Error('denied')) } });
      }
      w.eval(copyScript);
      w.eval(shareScript);
      await new Promise(resolve => w.addEventListener('DOMContentLoaded', resolve, { once: true }));
      w.document.querySelector('.quick-copy-btn').click();
      w.document.querySelector('.share-summary-btn').click();
      const done = vi.fn();
      const onError = vi.fn();
      w.copyTextToClipboard('private', done, onError);
      await Promise.resolve();
      await Promise.resolve();
      if (fallback) {
        expect(onError).not.toHaveBeenCalled();
        expect(w.console.warn).not.toHaveBeenCalled();
        expect(done).toHaveBeenCalledOnce();
        expect(w.a7s).toHaveBeenCalledWith('content_copied', { target: 'raw_url' });
        expect(w.a7s).toHaveBeenCalledWith('summary_shared', { method: 'copy' });
      } else {
        expect(onError).toHaveBeenCalledOnce();
        expect(w.console.warn).toHaveBeenCalledWith('copyTextToClipboard failed');
        expect(done).not.toHaveBeenCalled();
        expect(w.a7s).not.toHaveBeenCalled();
        expect(w.document.querySelector('.quick-copy-btn').classList.contains('copied')).toBe(false);
      }
      w.close();
    }
  });

  it('safely ignores unavailable or blocked analytics', () => {
    dom = new JSDOM('', { runScripts: 'outside-only' });
    const w = dom.window;
    w.eval(trackingHelper);
    expect(() => w.trackA7sEvent('content_copied', { target: 'summary' })).not.toThrow();
    w.a7s = () => { throw Error('blocked'); };
    expect(() => w.trackA7sEvent('summary_shared', { method: 'copy' })).not.toThrow();
  });

  it('keeps history analytics isolated when the tracker is missing or blocked', () => {
    dom = new JSDOM('', { runScripts: 'outside-only' });
    const start = history.indexOf('function trackA7sEvent');
    dom.window.eval(history.slice(start, history.indexOf('// ===================== 状态', start)));
    expect(() => dom.window.trackA7sEvent('history_queried', { has_filter: true })).not.toThrow();
    dom.window.a7s = () => { throw Error('blocked'); };
    expect(() => dom.window.trackA7sEvent('transcript_opened', { from: 'history' })).not.toThrow();
  });
});
