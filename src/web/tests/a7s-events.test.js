import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { installI18n } from './install-i18n.js';

const read = (path) => readFileSync(path, 'utf8');
const app = read('src/web/static/js/app.js');
const transcript = read('src/web/templates/transcript.html');
const history = read('src/web/static/history.html');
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

  it('does not record cancelled or invalid export links', () => {
    dom = new JSDOM('<div class="export-links-content"><a href="/view/secret?raw=notes">export</a></div>', { url: 'https://vta.test/', runScripts: 'outside-only' });
    const w = dom.window;
    w.a7s = vi.fn();
    w.copyTextToClipboard = vi.fn();
    const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
    w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
    const link = w.document.querySelector('a');
    link.addEventListener('click', event => event.preventDefault(), { capture: true, once: true });
    w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
    link.addEventListener('click', event => event.preventDefault());
    link.click();
    expect(w.a7s).not.toHaveBeenCalled();
    for (const href of ['', 'http://[', 'javascript:alert(1)']) {
      link.setAttribute('href', href);
      link.click();
      expect(w.a7s).not.toHaveBeenCalled();
    }
    link.setAttribute('href', '/view/secret?raw=notes');
    link.click();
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
    const helperStart = transcript.indexOf('function trackA7sEvent');
    w.eval(transcript.slice(helperStart, transcript.indexOf('document.addEventListener', helperStart)));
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

  it('records successful copies, sharing and export without copied values', () => {
    dom = new JSDOM(`<!doctype html><button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"></button><button class="share-summary-btn"></button><div class="export-links-content"><a href="/view/secret?page=notes">export</a></div>`, { url: 'https://vta.test/view/secret', runScripts: 'outside-only' });
    const w = dom.window;
    w.a7s = vi.fn();
    let done;
    w.copyTextToClipboard = vi.fn((_text, callback) => { done = callback; });
    const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
    w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
    w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
    w.document.querySelector('.quick-copy-btn').click();
    w.copyTextToClipboard('secret', () => {});
    expect(w.a7s).not.toHaveBeenCalled();
    done();
    expect(w.a7s).toHaveBeenCalledWith('content_copied', { target: 'raw_url' });
    w.document.querySelector('.share-summary-btn').click();
    w.copyTextToClipboard('private summary', () => {});
    done();
    expect(w.a7s).toHaveBeenCalledWith('summary_shared', { method: 'copy' });
    const link = w.document.querySelector('a');
    link.addEventListener('click', e => e.preventDefault());
    link.click();
    expect(w.a7s).toHaveBeenCalledWith('export_clicked', { format: 'page', kind: 'notes' });
    expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/secret|private/);
  });

  it('does not attribute later programmatic copies to an earlier button click', async () => {
    dom = new JSDOM('<button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"></button><button class="share-summary-btn"></button>',
      { url: 'https://vta.test/', runScripts: 'outside-only' });
    const w = dom.window;
    w.a7s = vi.fn();
    w.copyTextToClipboard = (_text, done) => done();
    const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
    w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
    w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
    const copyButton = w.document.querySelector('.quick-copy-btn');
    copyButton.addEventListener('click', () => {
      w.copyTextToClipboard('first', () => {});
      w.copyTextToClipboard('same click', () => {});
    });
    copyButton.click();
    expect(w.a7s).toHaveBeenCalledWith('content_copied', { target: 'raw_url' });
    w.copyTextToClipboard('second', () => {});
    expect(w.a7s).toHaveBeenCalledTimes(1);
    w.document.querySelector('.share-summary-btn').click();
    await Promise.resolve();
    w.copyTextToClipboard('third', () => {});
    expect(w.a7s).toHaveBeenCalledTimes(1);
  });

  it('reports clipboard failures via callback or warning without success events', async () => {
    for (const clipboard of ['rejected', 'missing']) {
      dom = new JSDOM('<button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"><span class="quick-copy-action">copy</span></button>',
        { url: 'https://vta.test/', runScripts: 'outside-only' });
      const w = dom.window;
      w.a7s = vi.fn();
      w.console.warn = vi.fn();
      w.document.execCommand = vi.fn(() => false);
      if (clipboard === 'rejected') {
        Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: () => Promise.reject(new Error('denied')) } });
      }
      const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
      w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
      const base = read('src/web/templates/base.html');
      const marker = base.indexOf('<!-- 通用剪贴板复制脚本');
      const baseStart = base.indexOf('<script>', marker) + 8;
      w.eval(base.slice(baseStart, base.indexOf('</script>', baseStart)));
      w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
      w.document.querySelector('.quick-copy-btn').click();
      const done = vi.fn();
      const onError = vi.fn();
      w.copyTextToClipboard('private', done, onError);
      await Promise.resolve();
      await Promise.resolve();
      expect(onError).toHaveBeenCalledOnce();
      expect(w.console.warn).toHaveBeenCalledWith('copyTextToClipboard failed');
      expect(done).not.toHaveBeenCalled();
      expect(w.a7s).not.toHaveBeenCalled();
      w.close();
    }
  });

  it('reports copy and share only when the clipboard or fallback succeeds', async () => {
    for (const [clipboard, fallback, success] of [
    ['success', false, true],
    ['rejected', true, true],
    ['rejected', false, false],
    ['missing', false, false],
    ]) {
      dom = new JSDOM(`<!doctype html><button class="quick-copy-btn" data-path="/view/secret?raw=calibrated"><span class="quick-copy-action">copy</span></button><button class="share-summary-btn">share</button>`,
        { url: 'https://vta.test/view/secret', runScripts: 'outside-only' });
      const w = dom.window;
      w.a7s = vi.fn();
      w.document.execCommand = vi.fn(() => fallback);
      if (clipboard !== 'missing') {
        Object.defineProperty(w.navigator, 'clipboard', { value: { writeText: vi.fn(() => clipboard === 'success' ? Promise.resolve() : Promise.reject(new Error('denied'))) } });
      }
      const start = transcript.indexOf('<script>', transcript.indexOf('{% block extra_js %}')) + 8;
      w.eval(transcript.slice(start, transcript.indexOf('</script>', start)));
      const base = read('src/web/templates/base.html');
      const marker = base.indexOf('<!-- 通用剪贴板复制脚本');
      const baseStart = base.indexOf('<script>', marker) + 8;
      w.eval(base.slice(baseStart, base.indexOf('</script>', baseStart)));
      w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
      const share = w.document.querySelector('.share-summary-btn');
      const shareDone = vi.fn();
      share.addEventListener('click', () => w.copyTextToClipboard('private summary', shareDone));
      w.document.querySelector('.quick-copy-btn').click();
      share.click();
      await Promise.resolve();
      await Promise.resolve();
      if (success) {
        expect(w.a7s).toHaveBeenCalledWith('content_copied', { target: 'raw_url' });
        expect(w.a7s).toHaveBeenCalledWith('summary_shared', { method: 'copy' });
        expect(shareDone).toHaveBeenCalledOnce();
      } else {
        expect(w.a7s).not.toHaveBeenCalled();
        expect(shareDone).not.toHaveBeenCalled();
        expect(w.document.querySelector('.quick-copy-btn').classList.contains('copied')).toBe(false);
      }
      expect(w.document.execCommand).toHaveBeenCalledTimes(clipboard === 'success' ? 0 : 2);
      expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/secret|private/);
      w.close();
    }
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
