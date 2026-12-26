import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { JSDOM } from 'jsdom';
import { installI18n } from './install-i18n.js';

const require = createRequire(import.meta.url);
const realProtectedActionApi = require('../static/js/transcript-protected-action.js');

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const templatePath = path.resolve(__dirname, '../templates/transcript.html');
const templateSource = fs.readFileSync(templatePath, 'utf8');
const controllerScriptMarker = '<script src="/static/js/transcript-protected-action.js?v={{ asset_v }}"></script>';

function adapterSource() {
  const markerPosition = templateSource.indexOf(controllerScriptMarker);
  const scriptStart = templateSource.indexOf('<script>', markerPosition + controllerScriptMarker.length);
  const scriptEnd = templateSource.indexOf('</script>', scriptStart);
  return templateSource
    .slice(scriptStart + '<script>'.length, scriptEnd)
    .replace('{{ view_token|tojson }}', JSON.stringify('view-token-1'));
}

function createFixture({
  token = 'cached-token',
  withAuth = true,
  withController = true,
  useRealController = false,
  fetchImpl = null,
  deferTimers = false,
  chaptersData = JSON.stringify([
    { title: '第一章', start_time: 65 },
    { title: '第二章', start_time: 3661 },
  ]),
  withNotesSection = true,
} = {}) {
  const notesMarkup = withNotesSection ? `
    <div class="section" id="notes-generation-section">
      <div class="section-header">
        <h2>📚 详细笔记</h2>
        <span id="notesGenerationProgress" role="status" aria-live="polite"></span>
      </div>
      <div class="content" id="notes-generation-content"><p id="original-notes">按现有章节逐章生成更完整的阅读笔记。</p></div>
    </div>
    <script type="application/json" id="chapters-data">${chaptersData}</script>` : '';
  const dom = new JSDOM(`<!doctype html><body>
    <div id="protectedActionAuthStatus"></div>
    <dialog id="protectedActionAuthDialog" aria-labelledby="protectedActionAuthTitle" aria-describedby="protectedActionAuthDescription">
      <form id="protectedActionAuthForm">
        <h3 id="protectedActionAuthTitle">输入访问令牌</h3>
        <p id="protectedActionAuthDescription">description</p>
        <label for="protectedActionTokenInput">访问令牌</label>
        <input id="protectedActionTokenInput" />
        <button id="protectedActionAuthCancel" type="button">取消</button>
        <button id="protectedActionAuthSubmit" type="submit">确认</button>
        <p id="protectedActionAuthDialogStatus"></p>
      </form>
    </dialog>
    <button id="protectedActionAuthChange">change</button>
    <button id="protectedActionAuthClear">clear</button>
    <span id="recalibrateArea"><button id="recalibrateBtn" data-protected-action="recalibrate">recalibrate</button></span>
    <span id="resummarizeArea"><button id="resummarizeBtn" data-protected-action="resummarize">resummarize</button></span>
    <span id="generateNotesArea"><button id="generateNotesBtn" data-protected-action="generate_notes">generate notes</button></span>
    ${notesMarkup}
  </body>`, { runScripts: 'outside-only', url: 'https://example.test/view/view-token-1' });
  const authStorage = {
    readAuthToken: vi.fn(() => token),
    writeAuthToken: vi.fn(() => true),
    clearAuthToken: vi.fn(),
    snapshotAuthToken: vi.fn(() => token),
    buildAuthHeaders: vi.fn(() => (token ? { Authorization: `Bearer ${token}` } : {})),
    clearAuthTokenIfMatch: vi.fn(() => true),
  };
  const controller = {
    runProtectedAction: vi.fn(() => Promise.resolve()),
  };
  let capturedDependencies;
  if (withAuth) dom.window.VideoTranscriptAuthStorage = authStorage;
  if (fetchImpl) dom.window.fetch = fetchImpl;
  if (withController) {
    dom.window.VideoTranscriptProtectedAction = useRealController
      ? {
          createProtectedActionController: vi.fn((dependencies) => {
            capturedDependencies = dependencies;
            return realProtectedActionApi.createProtectedActionController({
              ...dependencies,
              fetchImpl: fetchImpl || dom.window.fetch,
            });
          }),
        }
      : {
          createProtectedActionController: vi.fn((dependencies) => {
            capturedDependencies = dependencies;
            return controller;
          }),
        };
  }
  const deferredTimers = [];
  dom.window.setTimeout = (callback) => {
    if (deferTimers) {
      deferredTimers.push(callback);
      return deferredTimers.length;
    }
    callback();
    return 1;
  };
  installI18n(dom.window);
  dom.window.eval(adapterSource());
  return {
    dom,
    authStorage,
    controller,
    getDependencies: () => capturedDependencies,
    runDeferredTimers: () => deferredTimers.splice(0).forEach((callback) => callback()),
  };
}

describe('transcript protected action page adapter', () => {
  beforeEach(() => vi.restoreAllMocks());

  it('maps each action and sends the Jinja view token to the controller after settling', async () => {
    const actionCases = [
      ['#recalibrateBtn', 'recalibrate'],
      ['#resummarizeBtn', 'resummarize'],
      ['#generateNotesBtn', 'generate_notes'],
    ];
    const calls = [];

    for (const [selector, action] of actionCases) {
      const fixture = createFixture();
      fixture.dom.window.document.querySelector(selector).click();
      await Promise.resolve();
      await Promise.resolve();
      calls.push(...fixture.controller.runProtectedAction.mock.calls.map(([name, token]) => [name, token]));
      expect(fixture.controller.runProtectedAction).toHaveBeenCalledTimes(1);
      expect(calls.at(-1)).toEqual([action, 'view-token-1']);
    }

    expect(calls).toEqual([
      ['recalibrate', 'view-token-1'],
      ['resummarize', 'view-token-1'],
      ['generate_notes', 'view-token-1'],
    ]);
  });

  it('blocks a second protected action while the first is pending and keeps it out of reload completion', async () => {
    const fixture = createFixture({ deferTimers: true });
    let finishFirst;
    fixture.controller.runProtectedAction.mockImplementationOnce(() => new Promise((resolve) => {
      finishFirst = () => {
        resolve();
        fixture.getDependencies().onSuccess({ taskId: 'task-1' });
      };
    }));
    const firstButton = fixture.dom.window.document.querySelector('#recalibrateBtn');
    const secondButton = fixture.dom.window.document.querySelector('#resummarizeBtn');
    const secondArea = fixture.dom.window.document.querySelector('#resummarizeArea');

    firstButton.click();
    secondButton.click();

    expect(fixture.controller.runProtectedAction).toHaveBeenCalledTimes(1);
    expect(secondButton.disabled).toBe(true);
    expect(secondButton.textContent).toBe('resummarize');

    finishFirst();
    await Promise.resolve();
    await Promise.resolve();

    expect(secondButton.disabled).toBe(true);
    expect(secondButton.textContent).toBe('resummarize');
    expect(secondArea.querySelector('.recalibrate-done')).toBeNull();

    secondButton.click();
    expect(fixture.controller.runProtectedAction).toHaveBeenCalledTimes(1);
    fixture.runDeferredTimers();
  });

  it('restores every protected action button after the active action fails', async () => {
    const fixture = createFixture();
    fixture.controller.runProtectedAction.mockRejectedValueOnce(new Error('POST network failure'));
    const buttons = [...fixture.dom.window.document.querySelectorAll('[data-protected-action]')];

    buttons[0].click();
    expect(buttons.every((button) => button.disabled)).toBe(true);

    await Promise.resolve();
    await Promise.resolve();

    expect(buttons.every((button) => !button.disabled)).toBe(true);
    expect(buttons.map((button) => button.textContent)).toEqual([
      'recalibrate',
      'resummarize',
      'generate notes',
    ]);
  });

  it('marks estimated chapter times in the notes skeleton', async () => {
    const fixture = createFixture({ chaptersData: JSON.stringify([
      { title: 'Estimated', start_time: 65, time_estimated: true },
      { title: 'Exact', start_time: 120 },
      { title: 'Missing', start_time: null, time_estimated: true },
    ]) });
    fixture.controller.runProtectedAction.mockImplementationOnce((_name, _token, callbacks) => {
      callbacks.onAccepted({ code: 202, data: { task_id: 'notes-task' } });
      return new Promise(() => {});
    });
    fixture.dom.window.document.querySelector('#generateNotesBtn').click();
    await Promise.resolve();
    const content = fixture.dom.window.document.querySelector('#notes-generation-content');
    expect(content.textContent).toContain('~01:05');
    expect(content.textContent).toContain('02:00');
    expect(content.textContent).not.toContain('~02:00');
    expect(content.textContent.match(/~/g)).toHaveLength(1);
  });

  it('renders notes skeleton progress and restores the original HTML after failure', async () => {
    const fixture = createFixture();
    let callbacks;
    let rejectAction;
    fixture.controller.runProtectedAction.mockImplementationOnce((_name, _token, actionCallbacks) => {
      callbacks = actionCallbacks;
      return new Promise((_resolve, reject) => { rejectAction = reject; });
    });
    const content = fixture.dom.window.document.querySelector('#notes-generation-content');
    const originalHtml = content.innerHTML;
    const button = fixture.dom.window.document.querySelector('#generateNotesBtn');

    button.click();
    await Promise.resolve();
    callbacks.onAccepted({ code: 202, data: { task_id: 'notes-task' } });

    expect(fixture.dom.window.document.querySelector('#notesGenerationCount').textContent)
      .toBe('已生成 0/2 章');
    expect(content.querySelector('#original-notes')).toBeNull();
    expect(content.querySelector('#notes-generation-content')).toBeNull();
    expect(content.querySelectorAll('[aria-current="true"]')).toHaveLength(0);
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe('详细笔记提交中...');

    callbacks.onPoll({ data: { status: 'processing', progress: { done: 1, total: 2 } } });
    expect(fixture.dom.window.document.querySelector('#notesGenerationCount').textContent)
      .toBe('已生成 1/2 章');
    expect(fixture.dom.window.document.querySelector('#notesGenerationProgress').textContent)
      .toMatch(/^详细笔记生成中 1\/2 章 · 已用 \d+:\d{2}$/);

    callbacks.onPoll({ data: { status: 'processing', progress: { done: 4, total: 2 } } });
    expect(fixture.dom.window.document.querySelector('#notesGenerationProgress').textContent)
      .toMatch(/^详细笔记生成中 · 已用 \d+:\d{2}$/);
    expect(fixture.dom.window.document.querySelector('#notesGenerationCount').textContent)
      .toBe('已生成 1/2 章');

    rejectAction(new Error('Polling timeout'));
    await Promise.resolve();
    await Promise.resolve();

    expect(content.innerHTML).toBe(originalHtml);
    expect(fixture.dom.window.document.querySelectorAll('#notes-generation-content')).toHaveLength(1);
    expect(fixture.dom.window.document.querySelectorAll('#original-notes')).toHaveLength(1);
    expect(button.disabled).toBe(false);
  });

  it('fails safely when chapters JSON or notes DOM is unavailable', async () => {
    const malformed = createFixture({ chaptersData: '{not-json' });
    const malformedError = vi.spyOn(malformed.dom.window.console, 'error').mockImplementation(() => {});
    let malformedCallbacks;
    let rejectMalformedAction;
    malformed.controller.runProtectedAction.mockImplementationOnce((_name, _token, callbacks) => {
      malformedCallbacks = callbacks;
      callbacks.onAccepted({ code: 202, data: { task_id: 'malformed-notes-task' } });
      return new Promise((_resolve, reject) => { rejectMalformedAction = reject; });
    });
    const malformedButton = malformed.dom.window.document.querySelector('#generateNotesBtn');
    malformedButton.click();
    await Promise.resolve();
    const malformedContent = malformed.dom.window.document.querySelector('#notes-generation-content');
    expect(malformedContent.textContent).toContain('按现有章节');
    expect(malformedButton.disabled).toBe(true);
    expect(malformedButton.textContent).toBe('详细笔记提交中...');
    expect(malformed.dom.window.document.querySelector('#generateNotesArea').textContent)
      .toBe('详细笔记提交中...');
    expect(malformed.dom.window.document.querySelector('.recalibrate-error')).toBeNull();
    expect(malformedError).toHaveBeenCalledWith(
      'Notes skeleton render failed, falling back to text progress'
    );

    malformedCallbacks.onPoll({ data: { status: 'processing', progress: { done: 1, total: 2 } } });
    expect(malformed.dom.window.document.querySelector('#notesGenerationProgress').textContent)
      .toMatch(/^详细笔记生成中 1\/2 章 · 已用 \d+:\d{2}$/);

    malformed.dom.window.document.querySelector('#notesGenerationCount').textContent = '残留计数';
    rejectMalformedAction(new Error('Malformed chapters failure'));
    await Promise.resolve();
    await Promise.resolve();

    expect(malformed.dom.window.document.querySelector('#notesGenerationProgress').textContent).toBe('');
    expect(malformed.dom.window.document.querySelector('#notesGenerationCount').textContent).toBe('');
    expect(malformedButton.disabled).toBe(false);
    expect(malformed.dom.window.document.querySelector('.recalibrate-error').textContent)
      .toBe('Malformed chapters failure');

    const missingDom = createFixture({ withNotesSection: false });
    const missingDomError = vi.spyOn(missingDom.dom.window.console, 'error').mockImplementation(() => {});
    missingDom.controller.runProtectedAction.mockImplementationOnce((_name, _token, callbacks) => {
      callbacks.onAccepted({ code: 202, data: { task_id: 'missing-notes-dom-task' } });
      return Promise.resolve();
    });
    const missingDomButton = missingDom.dom.window.document.querySelector('#generateNotesBtn');
    missingDomButton.click();
    await Promise.resolve();
    expect(missingDomButton.disabled).toBe(true);
    expect(missingDomButton.textContent).toBe('详细笔记提交中...');
    expect(missingDom.dom.window.document.querySelector('.recalibrate-error')).toBeNull();
    expect(missingDomError).toHaveBeenCalledWith(
      'Notes skeleton render failed, falling back to text progress'
    );
  });

  it('does not open the prompt for a cached-token action', async () => {
    const fixture = createFixture({ token: 'cached-token' });
    fixture.dom.window.document.querySelector('#recalibrateBtn').click();
    await Promise.resolve();

    expect(fixture.dom.window.document.querySelector('#protectedActionAuthDialog').hasAttribute('open')).toBe(false);
    expect(fixture.getDependencies().promptToken).toBeTypeOf('function');
  });

  it('shares one prompt, focuses input, submits with Enter, and restores trigger focus', async () => {
    const fixture = createFixture({ token: null });
    fixture.controller.runProtectedAction.mockImplementation(() => {
      const dependencies = fixture.getDependencies();
      return dependencies.promptToken().then((newToken) => {
        dependencies.authStorage.writeAuthToken(newToken);
      });
    });
    const firstButton = fixture.dom.window.document.querySelector('#recalibrateBtn');
    const secondButton = fixture.dom.window.document.querySelector('#resummarizeBtn');
    firstButton.focus();
    firstButton.click();
    secondButton.click();
    await Promise.resolve();
    const dialog = fixture.dom.window.document.querySelector('#protectedActionAuthDialog');
    const input = fixture.dom.window.document.querySelector('#protectedActionTokenInput');
    expect(dialog.hasAttribute('open')).toBe(true);
    expect(fixture.dom.window.document.activeElement).toBe(input);

    input.value = 'entered-token';
    fixture.dom.window.document.querySelector('#protectedActionAuthForm').dispatchEvent(
      new fixture.dom.window.Event('submit', { bubbles: true, cancelable: true })
    );
    await Promise.resolve();
    expect(fixture.authStorage.writeAuthToken).toHaveBeenCalledWith('entered-token');
    expect(dialog.hasAttribute('open')).toBe(false);
    expect(fixture.dom.window.document.activeElement).toBe(firstButton);
  });

  it('Escape rejects the prompt and clear/change never starts an action', async () => {
    const fixture = createFixture({ token: null });
    const change = fixture.dom.window.document.querySelector('#protectedActionAuthChange');
    const clear = fixture.dom.window.document.querySelector('#protectedActionAuthClear');
    change.click();
    const dialog = fixture.dom.window.document.querySelector('#protectedActionAuthDialog');
    dialog.dispatchEvent(new fixture.dom.window.Event('cancel', { bubbles: true, cancelable: true }));
    clear.click();
    await Promise.resolve();

    expect(fixture.authStorage.clearAuthToken).toHaveBeenCalledTimes(1);
    expect(fixture.controller.runProtectedAction).not.toHaveBeenCalled();
    expect(dialog.hasAttribute('open')).toBe(false);
  });

  it('does not claim transcript auth clear success when storage clear fails', () => {
    const fixture = createFixture({ token: 'transcript-clear-token' });
    fixture.authStorage.clearAuthToken.mockReturnValue(false);

    fixture.dom.window.document.querySelector('#protectedActionAuthClear').click();

    expect(fixture.dom.window.document.querySelector('#protectedActionAuthStatus').textContent)
      .toContain('访问令牌清除失败');
    expect(fixture.dom.window.document.querySelector('#protectedActionAuthStatus').textContent)
      .not.toContain('访问令牌已清除');
  });

  it('Escape silently restores the action trigger and its focus', async () => {
    const fixture = createFixture({ token: null });
    fixture.controller.runProtectedAction.mockImplementation(() => (
      fixture.getDependencies().promptToken()
    ));
    const button = fixture.dom.window.document.querySelector('#recalibrateBtn');
    const area = fixture.dom.window.document.querySelector('#recalibrateArea');
    button.focus();
    button.click();

    const dialog = fixture.dom.window.document.querySelector('#protectedActionAuthDialog');
    dialog.dispatchEvent(new fixture.dom.window.Event('cancel', { bubbles: true, cancelable: true }));
    await Promise.resolve();
    await Promise.resolve();

    expect(dialog.hasAttribute('open')).toBe(false);
    expect(button.disabled).toBe(false);
    expect(fixture.dom.window.document.activeElement).toBe(button);
    expect(area.querySelector('.recalibrate-error')).toBeNull();
    expect(area.textContent).toBe('recalibrate');
  });

  it('fails closed when either shared browser script is unavailable', () => {
    const fixture = createFixture({ withAuth: false });

    expect(fixture.dom.window.document.querySelector('#recalibrateBtn').disabled).toBe(true);
    expect(fixture.dom.window.document.querySelector('#resummarizeBtn').disabled).toBe(true);
    expect(fixture.dom.window.document.querySelector('#generateNotesBtn').disabled).toBe(true);
    expect(fixture.dom.window.document.querySelector('#protectedActionAuthStatus').textContent)
      .toContain('安全错误：统一鉴权模块加载失败，已禁用受保护操作');
  });

  it('uses text nodes for network errors and restores the action button', async () => {
    const fixture = createFixture();
    fixture.controller.runProtectedAction.mockRejectedValue(new Error('POST network failure'));
    const area = fixture.dom.window.document.querySelector('#recalibrateArea');
    fixture.dom.window.document.querySelector('#recalibrateBtn').click();
    await Promise.resolve();
    await Promise.resolve();

    expect(area.querySelector('span').textContent).toBe('提交结果不确定，请勿自动重试');
    expect(area.querySelector('span').children).toHaveLength(0);
    expect(area.querySelector('button').disabled).toBe(false);
  });

  it('formats structured business error details safely while preserving 403/404 and non-JSON fallbacks', async () => {
    const cases = [
      {
        error: Object.assign(new Error('POST HTTP 400'), {
          status: 400,
          errorCode: 'notes_transcript_missing',
          detail: '缓存中没有转录数据，无法生成详细笔记',
        }),
        expected: '缓存中没有转录数据，无法生成详细笔记',
      },
      {
        error: Object.assign(new Error('HTTP 409'), {
          status: 409,
          errorCode: 'notes_chapters_required',
          detail: '详细笔记依赖已生成的章节层，请先生成章节后再重试',
        }),
        expected: '详细笔记依赖已生成的章节层，请先生成章节后再重试',
      },
      {
        error: Object.assign(new Error('POST HTTP 503'), {
          status: 503,
          errorCode: 'task_capacity_reached',
          detail: '<img src=x onerror=alert(1)> 任务处理已达上限，请稍后重试',
        }),
        expected: '<img src=x onerror=alert(1)> 任务处理已达上限，请稍后重试',
      },
      {
        error: Object.assign(new Error('HTTP 403'), {
          status: 403,
          errorCode: 'notes_ownership_denied',
          detail: '无权对该任务生成详细笔记',
        }),
        expected: '无权限，访问令牌不会更换。',
      },
      {
        error: Object.assign(new Error('HTTP 404'), {
          status: 404,
          errorCode: 'transcript_not_found',
          detail: '未找到对应的转录数据',
        }),
        expected: '未找到转录数据，访问令牌不会更换。',
      },
      {
        error: Object.assign(new Error('HTTP 409'), { status: 409 }),
        expected: '当前任务状态不允许操作，访问令牌不会更换。',
      },
      {
        error: Object.assign(new Error('POST HTTP 502'), { status: 502 }),
        expected: 'POST HTTP 502',
      },
    ];

    for (const testCase of cases) {
      const fixture = createFixture();
      fixture.controller.runProtectedAction.mockRejectedValueOnce(testCase.error);
      const area = fixture.dom.window.document.querySelector('#generateNotesArea');
      fixture.dom.window.document.querySelector('#generateNotesBtn').click();
      await Promise.resolve();
      await Promise.resolve();

      const statusSpan = area.querySelector('.recalibrate-error');
      expect(statusSpan).not.toBeNull();
      expect(statusSpan.textContent).toBe(testCase.expected);
      expect(statusSpan.children).toHaveLength(0);
    }
  });

  it('skips notes skeleton and triggers reload directly when real controller receives already_exists', async () => {
    const fetchImpl = vi.fn().mockResolvedValueOnce({
      status: 200,
      ok: true,
      json: vi.fn(async () => ({
        code: 200,
        message: '详细笔记已存在',
        data: { view_token: 'view-token-1', status: 'already_exists' },
      })),
    });
    const fixture = createFixture({
      useRealController: true,
      fetchImpl,
      deferTimers: true,
    });
    const section = fixture.dom.window.document.querySelector('#notes-generation-section');
    const content = fixture.dom.window.document.querySelector('#notes-generation-content');
    const area = fixture.dom.window.document.querySelector('#generateNotesArea');

    fixture.dom.window.document.querySelector('#generateNotesBtn').click();
    for (let index = 0; index < 10; index += 1) await Promise.resolve();

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(content.querySelector('.notes-generation-skeleton')).toBeNull();
    expect(content.querySelector('#original-notes')).not.toBeNull();
    expect(section.getAttribute('aria-busy')).toBeNull();
    expect(area.querySelector('.recalibrate-error')).toBeNull();
    expect(area.querySelector('.recalibrate-done').textContent).toBe('处理完成，正在刷新...');
  });
});
