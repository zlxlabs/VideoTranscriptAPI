// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { installI18n } from './install-i18n.js';

const indexSource = readFileSync('src/web/static/index.html', 'utf-8');
const authSource = readFileSync('src/web/static/js/auth-storage.js', 'utf-8');
const appSource = readFileSync('src/web/static/js/app.js', 'utf-8');
const historySource = readFileSync('src/web/static/history.html', 'utf-8');

let dom;

function decodeBase64Url(str) {
  const padded = str + '='.repeat((4 - (str.length % 4)) % 4);
  const base64 = padded.replace(/-/g, '+').replace(/_/g, '/');
  const binary = atob(base64);
  const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
  return JSON.parse(new TextDecoder().decode(bytes));
}

const originalFetch = globalThis.fetch;

async function installIndexPage({ token = 'test-token', capabilities = undefined } = {}) {
  dom = new JSDOM(indexSource, {
    url: 'https://vta.test/add_task_by_web',
    runScripts: 'outside-only',
  });
  const { window } = dom;
  window.TextEncoder = globalThis.TextEncoder;
  if (!window.crypto) {
    Object.defineProperty(window, 'crypto', { value: globalThis.crypto, configurable: true });
  }
  dom.window.HTMLElement.prototype.scrollIntoView = vi.fn();
  window.matchMedia = vi.fn((media) => ({
    matches: false,
    media,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));

  const caps = capabilities !== undefined ? capabilities : {
    enabled: true,
    default_retention: '30d',
    retention_options: ['30d', 'never'],
    limits: {
      max_file_mib: 100,
      max_media_hours: 2,
      receive_concurrency: 1,
      upload_temp_budget_mib: 500,
    },
  };
  dom.caps = caps;

  window.fetch = vi.fn(async (url, options = {}) => {
    if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
      if (!caps) {
        throw new Error('Capabilities 401 / unavailable');
      }
      return {
        ok: true,
        status: 200,
        json: async () => caps,
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ code: 200, data: {} }),
    };
  });
  globalThis.fetch = vi.fn((url, options) => window.fetch(url, options));

  window.eval(authSource);
  if (token) {
    window.VideoTranscriptAuthStorage.writeAuthToken(token, { remember: true });
  }
  installI18n(window);
  window.eval(appSource);

  if (token && caps && window.checkUploadCapabilities) {
    await window.checkUploadCapabilities();
  }

  // Allow microtasks and timers
  await new Promise((resolve) => setTimeout(resolve, 10));
}

afterEach(() => {
  vi.clearAllTimers();
  globalThis.fetch = originalFetch;
  dom?.window?.close();
  vi.restoreAllMocks();
});

describe('local upload frontend logic', () => {
  it('correctly constructs metadata with exactly 6 required fields and base64url encoding', async () => {
    await installIndexPage();
    const { window } = dom;

    const file = new window.File(['fake audio content'], '测试录音.mp3', { type: 'audio/mp3' });
    const metadata = window.buildUploadMetadata(file, {
      title: '中文标题测试',
      sourceUrl: 'https://example.com/source',
      retention: '30d',
      processingOptions: {
        calibrate: true,
        summarize: true,
        infer_speaker_names: false,
        chapters: true,
      },
    });

    const expectedKeys = ['filename', 'byte_size', 'title', 'source_url', 'retention', 'processing_options'];
    expect(Object.keys(metadata).sort()).toEqual(expectedKeys.sort());
    expect(metadata.filename).toBe('测试录音.mp3');
    expect(metadata.byte_size).toBe(file.size);
    expect(metadata.title).toBe('中文标题测试');
    expect(metadata.source_url).toBe('https://example.com/source');
    expect(metadata.retention).toBe('30d');
    expect(metadata.processing_options.infer_speaker_names).toBe(false);

    const encoded = window.encodeUploadMetadata(metadata);
    expect(encoded).not.toContain('+');
    expect(encoded).not.toContain('/');
    expect(encoded).not.toContain('=');

    const decoded = decodeBase64Url(encoded);
    expect(decoded).toEqual(metadata);
  });

  it('sets optional title and source_url to null when empty', async () => {
    await installIndexPage();
    const { window } = dom;

    const file = new window.File(['sample'], 'sample.wav', { type: 'audio/wav' });
    const metadata = window.buildUploadMetadata(file, {
      title: '   ',
      sourceUrl: '',
      retention: '30d',
      processingOptions: { calibrate: true, summarize: false, infer_speaker_names: false, chapters: false },
    });

    expect(metadata.title).toBeNull();
    expect(metadata.source_url).toBeNull();
    expect(metadata.processing_options.summarize).toBe(false);
  });

  it('generates valid Idempotency-Key adhering to epoch_ms-UUID format', async () => {
    await installIndexPage();
    const { window } = dom;

    const key = window.generateUploadIdempotencyKey();
    expect(key).toMatch(/^\d+-[0-9a-fA-F-]+$/);
  });

  it('still generates epoch_ms-UUID keys when crypto.randomUUID is unavailable (plain HTTP origin)', async () => {
    await installIndexPage();
    const { window } = dom;

    const originalCrypto = window.crypto;
    Object.defineProperty(window, 'crypto', {
      configurable: true,
      value: { getRandomValues: (array) => originalCrypto.getRandomValues(array) },
    });
    try {
      const key = window.generateUploadIdempotencyKey();
      expect(key).toMatch(/^\d+-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    } finally {
      Object.defineProperty(window, 'crypto', { configurable: true, value: originalCrypto });
    }
  });

  it('switches between URL mode and Upload mode without breaking URL transcription', async () => {
    await installIndexPage();
    const { document } = dom.window;

    const uploadTab = document.getElementById('mode-tab-upload');
    const urlTab = document.getElementById('mode-tab-url');
    const urlPanel = document.getElementById('url-mode-panel');
    const uploadPanel = document.getElementById('upload-mode-panel');

    expect(uploadTab).toBeTruthy();
    expect(urlTab).toBeTruthy();

    // Default is URL mode
    expect(urlPanel.hidden).toBe(false);
    expect(uploadPanel.hidden).toBe(true);

    // Switch to upload mode
    uploadTab.click();
    expect(urlPanel.hidden).toBe(true);
    expect(uploadPanel.hidden).toBe(false);

    // Switch back to URL mode
    urlTab.click();
    expect(urlPanel.hidden).toBe(false);
    expect(uploadPanel.hidden).toBe(true);
  });

  it('disables speaker recognition in upload mode with hint, never sends true, and restores link memory when switching back', async () => {
    await installIndexPage();
    const { window } = dom;
    const { document } = window;

    const speakerCheckbox = document.getElementById('speaker-recognition');
    const speakerHint = document.getElementById('speaker-upload-hint');
    const summary = document.getElementById('transcription-options-summary');
    const uploadTab = document.getElementById('mode-tab-upload');
    const urlTab = document.getElementById('mode-tab-url');

    // Check speaker recognition in URL mode
    speakerCheckbox.checked = true;
    speakerCheckbox.dispatchEvent(new window.Event('change', { bubbles: true }));
    expect(speakerCheckbox.disabled).toBe(false);
    expect(speakerCheckbox.checked).toBe(true);
    expect(speakerHint.hidden).toBe(true);
    expect(summary.textContent).toContain('已启用说话人识别');

    // Switch to upload mode: disabled, unchecked, hint shown
    uploadTab.click();
    expect(speakerCheckbox.disabled).toBe(true);
    expect(speakerCheckbox.checked).toBe(false);
    expect(speakerHint.hidden).toBe(false);
    expect(speakerHint.textContent).toContain('本地上传暂不支持说话人识别');
    expect(summary.textContent).toContain('本地上传暂不支持说话人识别');

    // Upload request header JSON never serializes infer_speaker_names: true
    const file = new window.File(['audio-bytes'], 'no-speaker.mp3', { type: 'audio/mp3' });
    window.selectUploadFile(file);
    let sentMetadata = null;
    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        sentMetadata = decodeBase64Url(options.headers['X-Upload-Metadata']);
        return {
          ok: true,
          status: 202,
          json: async () => ({
            upload_id: 'up-no-spk',
            state: 'accepted',
            task_id: 'task-no-spk',
            view_token: 'upload_view_no_spk',
            retention: '30d',
            expires_at: null,
            share_active: true,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));
    expect(sentMetadata).toBeTruthy();
    expect(sentMetadata.processing_options.infer_speaker_names).toBe(false);
    expect(
      window.buildUploadMetadata(file, {
        processingOptions: { calibrate: true, summarize: true, infer_speaker_names: true, chapters: true },
      }).processing_options.infer_speaker_names,
    ).toBe(false);

    // Switch back to URL mode: re-enabled and original checked memory restored
    urlTab.click();
    expect(speakerCheckbox.disabled).toBe(false);
    expect(speakerCheckbox.checked).toBe(true);
    expect(speakerHint.hidden).toBe(true);
    expect(summary.textContent).toContain('已启用说话人识别');
    expect(JSON.parse(window.localStorage.getItem('vta_speaker_recognition'))).toBe(true);
  });

  it('disables upload submission and shows notice when capabilities.enabled is false', async () => {
    await installIndexPage({
      capabilities: {
        enabled: false,
        default_retention: '30d',
        retention_options: ['30d', 'never'],
        limits: { max_file_mib: 100, max_media_hours: 2, receive_concurrency: 1, upload_temp_budget_mib: 500 },
      },
    });
    const { window } = dom;
    const { document } = window;

    document.getElementById('mode-tab-upload').click();
    const banner = document.getElementById('upload-disabled-banner');
    expect(banner.hidden).toBe(false);

    const file = new window.File(['abc'], 'clip.mp4', { type: 'video/mp4' });
    window.selectUploadFile(file);

    const submitBtn = document.getElementById('submit-btn');
    expect(submitBtn.disabled).toBe(true);
  });

  it('rejects files exceeding limits.max_file_mib', async () => {
    await installIndexPage({
      capabilities: {
        enabled: true,
        default_retention: '30d',
        retention_options: ['30d', 'never'],
        limits: { max_file_mib: 1, max_media_hours: 1, receive_concurrency: 1, upload_temp_budget_mib: 10 },
      },
    });
    const { window } = dom;
    const { document } = window;
    document.getElementById('mode-tab-upload').click();

    // 2 MiB file exceeding 1 MiB limit
    const largeContent = new Uint8Array(2 * 1024 * 1024);
    const file = new window.File([largeContent], 'large.mp4', { type: 'video/mp4' });

    window.selectUploadFile(file);
    const feedback = document.getElementById('upload-input-feedback');
    expect(feedback.hidden).toBe(false);
    expect(feedback.textContent).toContain('超出限制');

    const submitBtn = document.getElementById('submit-btn');
    expect(submitBtn.disabled).toBe(true);
  });

  it('resets retention to 30d when a new file is chosen', async () => {
    await installIndexPage();
    const { window } = dom;
    const { document } = window;
    document.getElementById('mode-tab-upload').click();

    const file1 = new window.File(['abc'], 'clip1.mp4', { type: 'video/mp4' });
    window.selectUploadFile(file1);

    // Explicitly choose never
    const neverRadio = document.querySelector('input[name="upload-retention"][value="never"]');
    neverRadio.checked = true;
    neverRadio.dispatchEvent(new window.Event('change'));
    expect(window.getUploadRetention()).toBe('never');

    // Select a second file
    const file2 = new window.File(['def'], 'clip2.mp4', { type: 'video/mp4' });
    window.selectUploadFile(file2);

    // Must reset to 30d
    expect(window.getUploadRetention()).toBe('30d');
    const defaultRadio = document.querySelector('input[name="upload-retention"][value="30d"]');
    expect(defaultRadio.checked).toBe(true);
  });

  it('prevents double submission on duplicate clicks for same upload intent', async () => {
    await installIndexPage();
    const { window } = dom;
    const { document } = window;
    document.getElementById('mode-tab-upload').click();

    const file = new window.File(['hello audio'], 'audio.mp3', { type: 'audio/mp3' });
    window.selectUploadFile(file);

    let uploadPostCalls = 0;
    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        uploadPostCalls += 1;
        // simulate delay
        await new Promise((resolve) => setTimeout(resolve, 50));
        return {
          ok: true,
          status: 202,
          json: async () => ({
            upload_id: 'up-1',
            state: 'accepted',
            task_id: 'task-1',
            view_token: 'upload_view_1',
            retention: '30d',
            expires_at: null,
            share_active: true,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    const form = document.getElementById('transcribe-form');
    // Double click / trigger submit twice
    const p1 = window.submitUploadForm(new window.Event('submit', { cancelable: true }));
    const p2 = window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    await Promise.all([p1, p2]);
    expect(uploadPostCalls).toBe(1);
  });

  it('queries receipt via /api/uploads/by-idempotency-key/{key} on network unknown without resending body', async () => {
    await installIndexPage();
    const { window } = dom;

    const file = new window.File(['bytes'], 'network.mp4', { type: 'video/mp4' });
    window.selectUploadFile(file);

    let postCount = 0;
    let queryKeyCalled = null;

    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        postCount += 1;
        throw new TypeError('NetworkError: Failed to fetch');
      }
      if (typeof url === 'string' && url.includes('/api/uploads/by-idempotency-key/')) {
        queryKeyCalled = url.split('/by-idempotency-key/')[1];
        return {
          ok: true,
          status: 200,
          json: async () => ({
            upload_id: 'up-unknown',
            state: 'accepted',
            task_id: 'task-unknown',
            view_token: 'upload_view_unknown',
            retention: '30d',
            expires_at: null,
            share_active: true,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    expect(postCount).toBe(1);
    expect(queryKeyCalled).toBeTruthy();
    expect(dom.window.document.getElementById('status-content').textContent).toContain('任务已受理');
  });

  it('binds snapshot to in-flight upload: history uses snapshot name and does not clear replacement file', async () => {
    await installIndexPage();
    const { window } = dom;

    const file1 = new window.File(['first-content'], 'first-file.wav', { type: 'audio/wav' });
    window.selectUploadFile(file1);

    let resolvePost;
    const postPromise = new Promise((resolve) => { resolvePost = resolve; });

    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        await postPromise;
        return {
          ok: true,
          status: 202,
          json: async () => ({
            upload_id: 'up-snapshot-1',
            state: 'accepted',
            task_id: 'task-snapshot-1',
            view_token: 'upload_view_snapshot',
            retention: '30d',
            expires_at: null,
            share_active: true,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    const submitPromise = window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    // While upload is in flight, user selects a replacement file
    const file2 = new window.File(['second-content'], 'replacement-file.wav', { type: 'audio/wav' });
    window.selectUploadFile(file2);

    resolvePost();
    await submitPromise;

    const history = window.TaskHistoryManager.getHistory();
    expect(history.length).toBe(1);
    expect(history[0].title).toBe('first-file.wav');

    // Replacement file should NOT be cleared
    const fileInfo = dom.window.document.getElementById('upload-file-info');
    expect(fileInfo.hidden).toBe(false);
    expect(dom.window.document.getElementById('upload-file-name').textContent).toBe('replacement-file.wav');
  });

  it('handles receiving receipt by showing in-progress status without writing to history or clearing file', async () => {
    await installIndexPage();
    const { window } = dom;

    const file = new window.File(['content'], 'receiving.wav', { type: 'audio/wav' });
    window.selectUploadFile(file);

    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        return {
          ok: true,
          status: 202,
          json: async () => ({
            upload_id: 'up-rec',
            state: 'receiving',
            task_id: null,
            view_token: null,
            retention: '30d',
            expires_at: null,
            share_active: false,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    const statusContent = dom.window.document.getElementById('status-content').textContent;
    expect(statusContent).not.toContain('任务已受理！');
    expect(statusContent).toContain('receiving');

    // No task in history
    expect(window.TaskHistoryManager.getHistory().length).toBe(0);

    // File not cleared
    const fileInfo = dom.window.document.getElementById('upload-file-info');
    expect(fileInfo.hidden).toBe(false);
  });

  it('queries receipt on HTTP 500 and prevents second POST body on repeated submission', async () => {
    await installIndexPage();
    const { window } = dom;

    const file = new window.File(['content-500'], 'committed-500.wav', { type: 'audio/wav' });
    window.selectUploadFile(file);

    let postCount = 0;
    let queryCount = 0;

    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/capabilities')) {
        return { ok: true, status: 200, json: async () => dom.caps };
      }
      if (typeof url === 'string' && url.endsWith('/api/uploads') && options.method === 'POST') {
        postCount += 1;
        return {
          ok: false,
          status: 500,
          json: async () => ({ detail: 'notification exception after commit' }),
        };
      }
      if (typeof url === 'string' && url.includes('/api/uploads/by-idempotency-key/')) {
        queryCount += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            upload_id: 'up-500-committed',
            state: 'accepted',
            task_id: 'task-500',
            view_token: 'view_500',
            retention: '30d',
            expires_at: null,
            share_active: true,
            error_code: null,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    expect(postCount).toBe(1);
    expect(queryCount).toBe(1);
    expect(dom.window.document.getElementById('status-content').textContent).toContain('任务已受理');
  });

  it('keeps an unknown upload intent separate from metadata with a colliding colon signature', async () => {
    await installIndexPage();
    const { window } = dom;
    const file = new window.File(['content'], 'test.mp4', { type: 'video/mp4' });
    window.selectUploadFile(file);

    const postKeys = [];
    const postBodies = [];
    const getKeys = [];
    const metadata = [];
    window.fetch = vi.fn(async (url, opts = {}) => {
      if (url.includes('/capabilities')) return { ok: true, status: 200, json: async () => dom.caps };
      if (url.endsWith('/api/uploads') && opts.method === 'POST') {
        postKeys.push(opts.headers['Idempotency-Key']);
        postBodies.push(opts.body);
        metadata.push(decodeBase64Url(opts.headers['X-Upload-Metadata']));
        if (postKeys.length === 1) {
          return { ok: false, status: 500, json: async () => ({ detail: 'server error' }) };
        }
        return {
          ok: true,
          status: 202,
          json: async () => ({ upload_id: 'up-collision', state: 'receiving', task_id: null, error_code: null }),
        };
      }
      if (url.includes('/by-idempotency-key/')) {
        getKeys.push(decodeURIComponent(url.split('/by-idempotency-key/')[1]));
        return { ok: false, status: 404, json: async () => ({ detail: 'not found' }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    });

    const title = window.document.getElementById('upload-title');
    const source = window.document.getElementById('upload-source-url');
    title.value = 'T';
    source.value = 'https://example.com/path:https://example.org';
    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    expect(postKeys.length).toBe(1);
    expect(getKeys).toEqual([postKeys[0]]);
    expect(dom.window.document.getElementById('status-content').textContent).toContain('上传状态待核实');

    title.value = 'T:https://example.com/path';
    source.value = 'https://example.org';
    await window.submitUploadForm(new window.Event('submit', { cancelable: true }));

    expect(postKeys.length).toBe(2);
    expect(postKeys[1]).not.toBe(postKeys[0]);
    expect(postBodies.every((body) => body === file)).toBe(true);
    expect(getKeys).toEqual([postKeys[0]]);
    expect(metadata.map(({ title, source_url }) => [title, source_url])).toEqual([
      ['T', 'https://example.com/path:https://example.org'],
      ['T:https://example.com/path', 'https://example.org'],
    ]);
    expect(dom.window.document.getElementById('status-content').textContent).toContain('文件已接收，等待排队受理');
    expect(dom.window.document.getElementById('status-content').textContent).not.toContain('任务已受理！');
    expect(window.TaskHistoryManager.getHistory()).toHaveLength(0);
  });


  it('disables submit button when capabilities are unresolved (fail-closed)', async () => {
    await installIndexPage({ token: 'test-token', capabilities: null });
    const { window } = dom;
    const { document } = window;
    document.getElementById('mode-tab-upload').click();

    const file = new window.File(['bytes'], 'test.wav', { type: 'audio/wav' });
    window.selectUploadFile(file);

    const submitBtn = document.getElementById('submit-btn');
    expect(submitBtn.disabled).toBe(true);
  });

  it('renders upload history item with retention, share badge, and stop share button', async () => {
    dom = new JSDOM(historySource, {
      url: 'https://vta.test/static/history.html',
      runScripts: 'outside-only',
    });
    const { window } = dom;
    window.matchMedia = vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));

    const uploadItem = {
      task_id: 'task-up-1',
      video_url: 'https://example.com/source.mp4',
      request_time: '2026-10-09T12:00:00',
      api_key_masked: 'test-…-token',
      view_token: null,
      upload_view_token: 'active_token_123',
      title: '测试本地视频',
      author: null,
      platform: 'local_upload',
      status: 'success',
      source: 'upload',
      upload_id: 'up-123',
      filename: 'test.mp4',
      source_url: 'https://example.com/source.mp4',
      retention: '30d',
      expires_at: null,
      share_active: true,
      share_inactive_reason: null,
      revoked_at: null,
    };

    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/audit/history')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            code: 200,
            data: {
              items: [uploadItem],
              total: 1,
              api_key_masked: 'test-…-token',
            },
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ code: 200, data: { webhooks: [], platforms: [], authors: [] } }) };
    });

    window.eval(authSource);
    window.VideoTranscriptAuthStorage.writeAuthToken('valid-token', { remember: true });
    installI18n(window);
    const scriptElements = dom.window.document.querySelectorAll('script');
    for (const s of scriptElements) {
      if (!s.src) {
        window.eval(s.textContent);
      }
    }

    await window.loadHistory();

    const listArea = dom.window.document.getElementById('listArea');
    expect(listArea.textContent).toContain('测试本地视频');
    expect(listArea.textContent).toContain('30天保留');
    expect(listArea.textContent).toContain('分享中');

    const stopBtn = listArea.querySelector('.btn-stop-share');
    expect(stopBtn).toBeTruthy();
    expect(stopBtn.getAttribute('data-upload-id')).toBe('up-123');

    const row = listArea.querySelector('.task-row');
    expect(row.getAttribute('data-vt')).toBe('active_token_123');
  });

  it('stops sharing after confirmation and calls DELETE /api/uploads/{id}/share', async () => {
    dom = new JSDOM(historySource, {
      url: 'https://vta.test/static/history.html',
      runScripts: 'outside-only',
    });
    const { window } = dom;
    window.confirm = vi.fn(() => true);

    let deleteCalled = false;
    window.fetch = vi.fn(async (url, options = {}) => {
      if (typeof url === 'string' && url.includes('/api/uploads/up-123/share') && options.method === 'DELETE') {
        deleteCalled = true;
        return {
          ok: true,
          status: 200,
          json: async () => ({ upload_id: 'up-123', share_active: false, revoked_at: '2026-10-09T12:30:00' }),
        };
      }
      if (typeof url === 'string' && url.includes('/api/audit/history')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            code: 200,
            data: {
              items: [],
              total: 0,
              api_key_masked: 'test-…-token',
            },
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ code: 200, data: { webhooks: [], platforms: [], authors: [] } }) };
    });

    window.eval(authSource);
    window.VideoTranscriptAuthStorage.writeAuthToken('valid-token', { remember: true });
    installI18n(window);
    const scriptElements = dom.window.document.querySelectorAll('script');
    for (const s of scriptElements) {
      if (!s.src) {
        window.eval(s.textContent);
      }
    }

    await window.loadHistory();
    await window.stopShare('up-123');
    expect(window.confirm).toHaveBeenCalledWith(
      '确认关闭公开分享？关闭后将停止后续阅读、导出与重新处理，但不立即擦除正文，也不取消在途处理与通知。'
    );
    expect(deleteCalled).toBe(true);
  });
});
