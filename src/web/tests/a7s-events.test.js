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
  await new Promise(resolve => w.addEventListener('DOMContentLoaded', resolve, { once: true }));
  return w;
}

describe('A7s business events', () => {
  it.each([['', 'url'], ['?url=https%3A%2F%2Fexample.com%2Fvideo', 'share_target']])('reports only accepted URL tasks, source %s', async (search, source) => {
    const w = await indexPage(search);
    w.a7s = vi.fn();
    const input = w.document.getElementById('share-content');
    input.value = 'https://example.com/video';
    input.dispatchEvent(new w.Event('input', { bubbles: true }));
    w.fetch = vi.fn(async () => ({ ok: true, json: async () => ({ code: 202, data: { task_id: 'id', view_token: 'secret-view' } }) }));
    await w.eval('submitTranscription')(new w.Event('submit', { cancelable: true }));
    expect(w.a7s).toHaveBeenCalledWith('task_submitted', { source, speaker_recognition: false });
    expect(JSON.stringify(w.a7s.mock.calls)).not.toMatch(/secret|example/);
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

  it.each([
    ['clipboard success', 'success', false, true],
    ['clipboard rejection with successful fallback', 'rejected', true, true],
    ['clipboard rejection with failed fallback', 'rejected', false, false],
    ['unavailable clipboard with failed fallback', 'missing', false, false],
  ])('%s reports only actual copies and shares', async (_label, clipboard, fallback, success) => {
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
