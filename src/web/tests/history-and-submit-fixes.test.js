// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { installI18n } from './install-i18n.js';

const historySource = readFileSync('src/web/static/history.html', 'utf-8');
const indexSource = readFileSync('src/web/static/index.html', 'utf-8');
const authSource = readFileSync('src/web/static/js/auth-storage.js', 'utf-8');
const appSource = readFileSync('src/web/static/js/app.js', 'utf-8');

const WEBHOOK_A = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-alpha-111';
const WEBHOOK_B = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-beta-222';

const inlineMarker = '// ===================== 状态 =====================';
const inlineMarkerIndex = historySource.indexOf(inlineMarker);
const inlineScriptStart = historySource.lastIndexOf('<script>', inlineMarkerIndex);
const inlineScriptEnd = historySource.indexOf('</script>', inlineScriptStart);
const historyInlineScript = historySource.slice(
  inlineScriptStart + '<script>'.length,
  inlineScriptEnd,
);

let dom;

function jsonResp(body, status = 200) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: vi.fn(async () => body),
  };
}

function mountHistory({ url = 'https://vta.test/static/history.html', token = 'tok-user-a', storageSeed = {}, lang = 'zh-CN', fetchImpl } = {}) {
  dom = new JSDOM(historySource, { url, runScripts: 'outside-only' });
  const { window } = dom;
  for (const [k, v] of Object.entries(storageSeed)) {
    window.localStorage.setItem(k, v);
  }
  window.console.error = vi.fn();
  window.fetch = vi.fn(fetchImpl);
  window.eval(authSource);
  if (token) {
    window.VideoTranscriptAuthStorage.writeAuthToken(token, { remember: true });
  }
  installI18n(window, lang);
  window.eval(historyInlineScript);
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  return { dom, window, document: window.document, fetchMock: window.fetch };
}

async function flush() {
  for (let i = 0; i < 4; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

afterEach(() => {
  vi.clearAllTimers();
  dom?.window?.close();
  dom = null;
  vi.restoreAllMocks();
});

describe('history webhook retention, aliases, status filter, and error classification', () => {
  it('retains selected webhook across search without writing secret webhook into URL, drops removed webhook, and clears on user switch (#422)', async () => {
    const historyCalls = [];
    let activeWebhooks = [WEBHOOK_A, WEBHOOK_B];
    const { window, document } = mountHistory({
      fetchImpl: async (url, options = {}) => {
        const auth = options.headers?.Authorization || '';
        const isUserB = auth === 'Bearer tok-user-b';
        if (url.includes('/api/audit/filter-options')) {
          return jsonResp({
            code: 200,
            data: {
              api_key_masked: isUserB ? 'tok-***-bbb' : 'tok-***-aaa',
              webhooks: isUserB ? [WEBHOOK_B] : activeWebhooks,
              platforms: ['youtube'],
              authors: ['Chan A'],
            },
          });
        }
        historyCalls.push(url);
        return jsonResp({
          code: 200,
          data: {
            api_key_masked: isUserB ? 'tok-***-bbb' : 'tok-***-aaa',
            timezone: 'Asia/Shanghai',
            total: 1,
            items: [{
              task_id: 't1',
              view_token: 'vt-1',
              title: 'Alpha Video',
              author: 'Chan A',
              platform: 'youtube',
              status: 'success',
              request_time: '2026-06-01 16:05:00',
              request_time_display: '2026-06-02 00:05:00',
              wechat_webhook: WEBHOOK_A,
            }],
          },
        });
      },
    });
    await flush();

    const webhookSel = document.getElementById('filterWebhook');
    webhookSel.value = WEBHOOK_A;
    webhookSel.dispatchEvent(new window.Event('change', { bubbles: true }));
    document.getElementById('filterQ').value = 'Alpha';
    await window.applyFilter();
    await flush();

    const lastCall = new URL(historyCalls.at(-1), 'https://vta.test');
    expect(lastCall.searchParams.get('webhook')).toBe(WEBHOOK_A);
    expect(lastCall.searchParams.get('q')).toBe('Alpha');
    expect(webhookSel.value).toBe(WEBHOOK_A);
    expect(window.location.search).toContain('q=Alpha');
    expect(window.location.search).not.toContain('webhook');
    expect(window.location.href).not.toContain('secret-alpha-111');
    expect(document.querySelector('.task-row[data-vt="vt-1"] .task-time')?.textContent).toBe('2026-06-02 00:05');

    // If server top-50 list omits WEBHOOK_A, rebuilding dropdown preserves selectedWebhook via dynamic option
    activeWebhooks = [WEBHOOK_B];
    await window.applyFilter();
    await flush();
    expect(webhookSel.value).toBe(WEBHOOK_A);
    expect(document.querySelector(`#filterWebhook option[value="${WEBHOOK_A}"]`)).not.toBeNull();
    expect(new URL(historyCalls.at(-1), 'https://vta.test').searchParams.get('webhook')).toBe(WEBHOOK_A);

    // Select WEBHOOK_B, then switch user -> webhook selection cleared
    webhookSel.value = WEBHOOK_B;
    webhookSel.dispatchEvent(new window.Event('change', { bubbles: true }));
    document.getElementById('apiKeyInput').value = 'tok-user-b';
    await window.loadHistory(0);
    await flush();
    expect(webhookSel.value).toBe('');
    expect(new URL(historyCalls.at(-1), 'https://vta.test').searchParams.get('webhook')).toBeNull();
  });

  it('preserves saved webhook aliases in dropdown and list across reload, including when masked identity arrives on history response, and isolates users (#459)', async () => {
    const sharedStorage = {
      'vta_webhook_alias_tok-***-aaa': JSON.stringify({ [WEBHOOK_A]: '研发提醒群' }),
    };

    // Case 1: filter-options omits api_key_masked; history response initializes it
    const first = mountHistory({
      token: 'tok-user-a',
      storageSeed: sharedStorage,
      fetchImpl: async (url) => {
        if (url.includes('/api/audit/filter-options')) {
          return jsonResp({
            code: 200,
            data: { webhooks: [WEBHOOK_A], platforms: ['youtube'], authors: [] },
          });
        }
        return jsonResp({
          code: 200,
          data: {
            api_key_masked: 'tok-***-aaa',
            timezone: 'Asia/Shanghai',
            total: 1,
            items: [{
              task_id: 't1',
              view_token: 'vt-1',
              title: 'Aliased Row',
              author: 'Chan A',
              platform: 'youtube',
              status: 'success',
              request_time: '2026-06-01 16:05:00',
              request_time_display: '2026-06-02 00:05:00',
              wechat_webhook: WEBHOOK_A,
            }],
          },
        });
      },
    });
    await flush();

    const optText = first.document.querySelector(`#filterWebhook option[value="${WEBHOOK_A}"]`)?.textContent;
    expect(optText).toBe('研发提醒群');
    expect(first.document.querySelector('.task-row .task-webhook')?.textContent).toBe('研发提醒群');
    first.dom.window.close();

    // Case 2: switching to user B with different api_key_masked does not reuse user A's alias bucket
    const second = mountHistory({
      token: 'tok-user-b',
      storageSeed: sharedStorage,
      fetchImpl: async (url) => {
        if (url.includes('/api/audit/filter-options')) {
          return jsonResp({
            code: 200,
            data: {
              api_key_masked: 'tok-***-bbb',
              webhooks: [WEBHOOK_A],
              platforms: ['youtube'],
              authors: [],
            },
          });
        }
        return jsonResp({
          code: 200,
          data: {
            api_key_masked: 'tok-***-bbb',
            timezone: 'Asia/Shanghai',
            total: 1,
            items: [{
              task_id: 't2',
              view_token: 'vt-2',
              title: 'User B Row',
              author: 'Chan B',
              platform: 'youtube',
              status: 'success',
              request_time: '2026-06-01 16:05:00',
              request_time_display: '2026-06-02 00:05:00',
              wechat_webhook: WEBHOOK_A,
            }],
          },
        });
      },
    });
    await flush();

    const userBOpt = second.document.querySelector(`#filterWebhook option[value="${WEBHOOK_A}"]`)?.textContent;
    expect(userBOpt).not.toBe('研发提醒群');
    expect(second.document.querySelector('.task-row .task-webhook')?.textContent).not.toBe('研发提醒群');
  });

  it('removes processing option, handles legacy ?status=processing without sending invalid query, and classifies 403/400/network errors (#441)', async () => {
    const historyUrls = [];
    let historyResponder = async () => jsonResp({
      code: 200,
      data: { api_key_masked: 'tok-***-aaa', timezone: 'Asia/Shanghai', total: 0, items: [] },
    });

    const { window, document } = mountHistory({
      url: 'https://vta.test/static/history.html?status=processing&read=unread&q=demo',
      fetchImpl: async (url) => {
        if (url.includes('/api/audit/filter-options')) {
          return jsonResp({
            code: 200,
            data: { api_key_masked: 'tok-***-aaa', webhooks: [], platforms: [], authors: [] },
          });
        }
        historyUrls.push(url);
        return historyResponder(url);
      },
    });
    await flush();

    expect(document.querySelector('#filterStatus option[value="processing"]')).toBeNull();
    const firstQuery = new URL(historyUrls[0], 'https://vta.test');
    expect(firstQuery.searchParams.get('status')).not.toBe('processing');
    expect(firstQuery.searchParams.get('status')).toBe('all');
    expect(window.location.search).not.toContain('status=processing');
    expect(window.location.search).toContain('read=unread');
    expect(window.location.search).toContain('q=demo');
    expect(document.getElementById('filterRead').value).toBe('unread');
    const notice = document.getElementById('filterNotice');
    expect(notice).not.toBeNull();
    expect(notice.style.display).not.toBe('none');
    expect(notice.textContent).toContain('处理中');

    // 403 permission error must not report network error and must keep auth token
    historyResponder = async () => jsonResp({ detail: '无权访问该资源' }, 403);
    await window.fetchHistory();
    await flush();
    expect(document.getElementById('listArea').textContent).toContain('无权访问');
    expect(document.getElementById('listArea').textContent).not.toContain('网络错误');
    expect(window.VideoTranscriptAuthStorage.readAuthToken()).toBe('tok-user-a');

    // 400 parameter error must not report network error
    historyResponder = async () => jsonResp({ detail: 'source 仅支持 upload 或 url' }, 400);
    await window.fetchHistory();
    await flush();
    expect(document.getElementById('listArea').textContent).toContain('查询参数无效');
    expect(document.getElementById('listArea').textContent).toContain('source 仅支持 upload 或 url');
    expect(document.getElementById('listArea').textContent).not.toContain('网络错误');

    // Genuine network error still displays network error copy
    historyResponder = async () => { throw new TypeError('Failed to fetch'); };
    await window.fetchHistory();
    await flush();
    expect(document.getElementById('listArea').textContent).toContain('网络错误');
  });
});

describe('URL submission sends explicit processing_options (#440)', () => {
  it('serializes unchecked calibrate and summarize/chapters options into POST /api/transcribe while preserving upload speaker disabling', async () => {
    dom = new JSDOM(indexSource, {
      url: 'https://vta.test/add_task_by_web',
      runScripts: 'outside-only',
    });
    const { window } = dom;
    const { document } = window;
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    window.matchMedia = vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    window.TextEncoder = TextEncoder;

    const postedBodies = [];
    window.fetch = vi.fn(async (url, options = {}) => {
      if (url === '/api/transcribe') {
        postedBodies.push(JSON.parse(options.body));
        return jsonResp({ code: 202, data: { task_id: 'task-1', view_token: 'vt-1' } });
      }
      return jsonResp({ enabled: true, default_retention: '30d', retention_options: ['30d', 'never'], limits: { max_file_mib: 100 } });
    });

    window.eval(authSource);
    window.VideoTranscriptAuthStorage.writeAuthToken('tok-url-test', { remember: true });
    installI18n(window);
    window.eval(appSource);
    document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await flush();

    // Uncheck calibrate and summarize
    document.getElementById('calibrate-option').checked = false;
    document.getElementById('summarize-option').checked = false;
    const input = document.getElementById('share-content');
    input.value = 'https://www.youtube.com/watch?v=opt-test-1';
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
    await window.eval('submitTranscription')(new window.Event('submit', { cancelable: true }));

    expect(postedBodies[0]).toEqual({
      url: 'https://www.youtube.com/watch?v=opt-test-1',
      use_speaker_recognition: false,
      processing_options: {
        calibrate: false,
        summarize: false,
        chapters: false,
      },
    });

    // Check calibrate only -> calibrate: true, summarize: false, chapters: false
    document.getElementById('calibrate-option').checked = true;
    document.getElementById('summarize-option').checked = false;
    input.value = 'https://www.youtube.com/watch?v=opt-test-2';
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
    await window.eval('submitTranscription')(new window.Event('submit', { cancelable: true }));

    expect(postedBodies[1]).toEqual({
      url: 'https://www.youtube.com/watch?v=opt-test-2',
      use_speaker_recognition: false,
      processing_options: {
        calibrate: true,
        summarize: false,
        chapters: false,
      },
    });

    // H-card regression guard: switching to upload disables speaker recognition
    document.getElementById('speaker-recognition').checked = true;
    document.getElementById('mode-tab-upload').click();
    expect(document.getElementById('speaker-recognition').disabled).toBe(true);
    expect(document.getElementById('speaker-recognition').checked).toBe(false);
  });
});
