import { createRequire } from 'node:module';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';

const require = createRequire(import.meta.url);
const modulePath = require.resolve('../static/js/transcript-protected-action.js');

function loadController() {
  delete require.cache[modulePath];
  return require(modulePath);
}

function response(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: vi.fn(async () => body),
  };
}

function authState(token = 'cached-token') {
  return {
    readAuthToken: vi.fn(() => token),
    snapshotAuthToken: vi.fn(() => token),
    buildAuthHeaders: vi.fn(() => token ? { Authorization: `Bearer ${token}` } : {}),
    clearAuthTokenIfMatch: vi.fn(() => true),
    writeAuthToken: vi.fn(() => true),
  };
}

function dependencies(overrides = {}) {
  const authStorage = overrides.authStorage || authState();
  return {
    authStorage,
    fetchImpl: overrides.fetchImpl || vi.fn(),
    promptToken: overrides.promptToken || vi.fn(async () => 'prompted-token'),
    eventTarget: overrides.eventTarget || { addEventListener: vi.fn(), removeEventListener: vi.fn() },
    ...overrides,
  };
}

async function flushPromises() {
  for (let index = 0; index < 20; index += 1) await Promise.resolve();
}

describe('transcript protected action controller', () => {
  beforeEach(() => vi.useRealTimers());
  afterEach(() => vi.restoreAllMocks());

  it('uses cached token without prompting and submits the canonical POST body', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-1' } }))
      .mockResolvedValueOnce(response(200, { code: 200, data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    await controller.runProtectedAction('recalibrate', 'view-1');

    expect(deps.promptToken).not.toHaveBeenCalled();
    expect(deps.fetchImpl.mock.calls[0][0]).toBe('/api/recalibrate');
    expect(JSON.parse(deps.fetchImpl.mock.calls[0][1].body)).toEqual({ view_token: 'view-1' });
  });

  it('invokes the optional poll callback for every valid status, including success', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    const onPoll = vi.fn();
    const onAccepted = vi.fn();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-poll-callback' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'queued' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'processing' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    const pending = controller.runProtectedAction('recalibrate', 'view-poll-callback', { onAccepted, onPoll });
    await vi.runOnlyPendingTimersAsync();
    await vi.advanceTimersByTimeAsync(3000);
    await vi.advanceTimersByTimeAsync(3000);
    await pending;

    expect(onPoll.mock.calls.map(([body]) => body.data.status)).toEqual([
      'queued',
      'processing',
      'success',
    ]);
    expect(onAccepted).toHaveBeenCalledWith({
      code: 202,
      data: { task_id: 'task-poll-callback' },
    });
  });

  it('continues polling when the accepted callback fails', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    const callbackError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const onAccepted = vi.fn(() => {
      throw new Error('Notes skeleton render failed, falling back to text progress');
    });
    const onPoll = vi.fn();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-accepted-failure' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'queued' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    const pending = controller.runProtectedAction('generate_notes', 'view-accepted-failure', {
      onAccepted,
      onPoll,
    });
    await vi.runOnlyPendingTimersAsync();
    await vi.advanceTimersByTimeAsync(3000);
    await pending;

    expect(onAccepted).toHaveBeenCalledTimes(1);
    expect(onPoll.mock.calls.map(([body]) => body.data.status)).toEqual(['queued', 'success']);
    expect(callbackError).toHaveBeenCalledWith('Protected action callback failed');
  });

  it('logs isolated poll callback failures without changing successful completion', async () => {
    const api = loadController();
    const deps = dependencies();
    const onPoll = vi.fn((body) => {
      if (body.data.status === 'queued') throw new Error('callback throw');
      return Promise.reject(new Error('callback rejection'));
    });
    const callbackError = vi.spyOn(console, 'error').mockImplementation(() => {});
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-callback-failure' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'queued' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    await controller.runProtectedAction('resummarize', 'view-callback-failure', { onPoll });
    await flushPromises();

    expect(onPoll).toHaveBeenCalledTimes(2);
    expect(callbackError).toHaveBeenCalledTimes(2);
    expect(callbackError).toHaveBeenNthCalledWith(1, 'Protected action callback failed');
    expect(callbackError).toHaveBeenNthCalledWith(2, 'Protected action callback failed');
  });

  it('prompts once when the canonical token is absent before POST', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.authStorage.readAuthToken.mockReturnValue(null);
    deps.authStorage.snapshotAuthToken.mockReturnValue('prompted-token');
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-missing-token' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    await controller.runProtectedAction('recalibrate', 'view-missing-token');

    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(deps.authStorage.writeAuthToken).toHaveBeenCalledWith('prompted-token');
  });

  it('does not POST when pagehide aborts while the initial token prompt is pending', async () => {
    const api = loadController();
    let resolvePrompt;
    const promptPending = new Promise((resolve) => { resolvePrompt = resolve; });
    const listeners = {};
    const deps = dependencies({
      eventTarget: {
        addEventListener: vi.fn((name, listener) => { listeners[name] = listener; }),
        removeEventListener: vi.fn(),
      },
      promptToken: vi.fn(() => promptPending),
    });
    deps.authStorage.readAuthToken.mockReturnValue(null);
    const controller = api.createProtectedActionController(deps);

    const pending = controller.runProtectedAction('recalibrate', 'view-prompt-abort');
    await flushPromises();
    listeners.pagehide();
    resolvePrompt('late-token');
    await expect(pending).rejects.toThrow('aborted');
    await flushPromises();

    expect(deps.fetchImpl).not.toHaveBeenCalled();
  });

  it('does not replay POST when pagehide aborts while a 401 refresh prompt is pending', async () => {
    const api = loadController();
    let resolvePrompt;
    const promptPending = new Promise((resolve) => { resolvePrompt = resolve; });
    const listeners = {};
    const deps = dependencies({
      eventTarget: {
        addEventListener: vi.fn((name, listener) => { listeners[name] = listener; }),
        removeEventListener: vi.fn(),
      },
      promptToken: vi.fn(() => promptPending),
    });
    deps.fetchImpl.mockResolvedValueOnce(response(401, { detail: 'expired' }));
    const controller = api.createProtectedActionController(deps);

    const pending = controller.runProtectedAction('resummarize', 'view-refresh-abort');
    await flushPromises();
    listeners.pagehide();
    resolvePrompt('late-refresh-token');
    await expect(pending).rejects.toThrow('aborted');
    await flushPromises();

    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('shares one prompt across concurrent 401 responses and replays each POST once', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.authStorage.readAuthToken
      .mockReturnValueOnce('old-token').mockReturnValue('new-token');
    deps.authStorage.snapshotAuthToken
      .mockReturnValueOnce('old-token').mockReturnValue('new-token');
    deps.fetchImpl
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-a' } }))
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-b' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    deps.promptToken = vi.fn(async () => 'new-token');
    const controller = api.createProtectedActionController(deps);

    await Promise.all([
      controller.runProtectedAction('recalibrate', 'view-a'),
      controller.runProtectedAction('resummarize', 'view-b'),
    ]);

    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(deps.authStorage.clearAuthTokenIfMatch).toHaveBeenCalledTimes(2);
    expect(deps.fetchImpl).toHaveBeenCalledTimes(6);
  });

  it('replays a late stale-token 401 with the newer token without prompting again', async () => {
    const api = loadController();
    let currentToken = 'old-token';
    let releaseLate401;
    const late401 = new Promise((resolve) => { releaseLate401 = resolve; });
    const authStorage = authState();
    authStorage.readAuthToken.mockImplementation(() => currentToken);
    authStorage.snapshotAuthToken.mockImplementation(() => currentToken);
    authStorage.buildAuthHeaders.mockImplementation(() => (
      currentToken ? { Authorization: `Bearer ${currentToken}` } : {}
    ));
    authStorage.clearAuthTokenIfMatch.mockImplementation((snapshot) => {
      if (currentToken !== snapshot) return false;
      currentToken = null;
      return true;
    });
    authStorage.writeAuthToken.mockImplementation((token) => {
      currentToken = token;
      return true;
    });
    const deps = dependencies({ authStorage });
    deps.promptToken = vi.fn(async () => 'new-token');
    deps.fetchImpl
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockImplementationOnce(() => late401)
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-late-a' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }))
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-late-b' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    const first = controller.runProtectedAction('recalibrate', 'view-late-a');
    const second = controller.runProtectedAction('resummarize', 'view-late-b');
    await flushPromises();
    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(currentToken).toBe('new-token');

    releaseLate401(response(401, { detail: 'expired' }));
    await Promise.all([first, second]);

    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(currentToken).toBe('new-token');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(6);
    expect(deps.fetchImpl.mock.calls[4][1].headers.Authorization).toBe('Bearer new-token');
  });

  it('stops POST after the one permitted 401 replay', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockResolvedValueOnce(response(401, { detail: 'expired again' }));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('recalibrate', 'view-post-401')).rejects.toThrow(
      'HTTP 401 after one replay'
    );
    expect(deps.fetchImpl).toHaveBeenCalledTimes(2);
  });

  it('reuses a newer token when a concurrent poll receives a late stale-token 401', async () => {
    const api = loadController();
    let currentToken = 'old-token';
    let releaseLate401;
    const late401 = new Promise((resolve) => { releaseLate401 = resolve; });
    const authStorage = authState();
    authStorage.readAuthToken.mockImplementation(() => currentToken);
    authStorage.snapshotAuthToken.mockImplementation(() => currentToken);
    authStorage.buildAuthHeaders.mockImplementation(() => (
      currentToken ? { Authorization: `Bearer ${currentToken}` } : {}
    ));
    authStorage.clearAuthTokenIfMatch.mockImplementation((snapshot) => {
      if (currentToken !== snapshot) return false;
      currentToken = null;
      return true;
    });
    authStorage.writeAuthToken.mockImplementation((token) => {
      currentToken = token;
      return true;
    });
    const deps = dependencies({ authStorage });
    deps.promptToken = vi.fn(async () => 'new-token');
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-poll-late-a' } }))
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-poll-late-b' } }))
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockImplementationOnce(() => late401)
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    const first = controller.runProtectedAction('recalibrate', 'view-poll-late-a');
    const second = controller.runProtectedAction('resummarize', 'view-poll-late-b');
    await flushPromises();
    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(currentToken).toBe('new-token');

    releaseLate401(response(401, { detail: 'expired' }));
    await Promise.all([first, second]);

    expect(deps.promptToken).toHaveBeenCalledTimes(1);
    expect(currentToken).toBe('new-token');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(6);
    expect(deps.fetchImpl.mock.calls[5][1].headers.Authorization).toBe('Bearer new-token');
  });

  it.each([403, 404, 409])('does not prompt or replay on HTTP %s', async (status) => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce(response(status, { detail: 'terminal' }));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('resummarize', 'view-2')).rejects.toThrow(`HTTP ${status}`);
    expect(deps.promptToken).not.toHaveBeenCalled();
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('never replays an ambiguous POST TypeError', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockRejectedValueOnce(new TypeError('network failed'));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('generate_notes', 'view-3')).rejects.toThrow('POST network failure');
    expect(deps.promptToken).not.toHaveBeenCalled();
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['missing task_id', { code: 202, data: {} }],
    ['wrong body code', { code: 500, data: { task_id: 'task-4' } }],
  ])('fails explicitly for %s', async (_label, body) => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce(response(202, body));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('recalibrate', 'view-4')).rejects.toThrow('task_id');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('fails explicitly for a non-JSON POST response', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce({ status: 202, ok: true, json: vi.fn(async () => { throw new SyntaxError('bad json'); }) });
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('recalibrate', 'view-5')).rejects.toThrow('non-JSON POST response');
  });

  it('times out an unresolved POST fetch at the absolute 600000ms deadline', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const success = vi.fn();
    const deps = dependencies({ onSuccess: success });
    deps.fetchImpl.mockImplementationOnce(() => new Promise(() => {}));
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('recalibrate', 'view-post-timeout');
    const outcome = { status: 'pending' };
    pending.then(
      () => { outcome.status = 'resolved'; },
      (error) => { outcome.status = 'rejected'; outcome.error = error; },
    );

    await vi.advanceTimersByTimeAsync(600000);
    await flushPromises();

    expect(outcome.status).toBe('rejected');
    expect(outcome.error).toMatchObject({ message: 'Polling timeout' });
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
    expect(deps.fetchImpl.mock.calls[0][1].signal.aborted).toBe(true);
    expect(success).not.toHaveBeenCalled();
  });

  it('times out an unresolved POST response body at the absolute 600000ms deadline', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const success = vi.fn();
    const deps = dependencies({ onSuccess: success });
    const postResponse = { status: 202, ok: true, json: vi.fn(() => new Promise(() => {})) };
    deps.fetchImpl.mockResolvedValueOnce(postResponse);
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('resummarize', 'view-body-timeout');
    const outcome = { status: 'pending' };
    pending.then(
      () => { outcome.status = 'resolved'; },
      (error) => { outcome.status = 'rejected'; outcome.error = error; },
    );
    await flushPromises();

    expect(postResponse.json).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(600000);
    await flushPromises();

    expect(outcome.status).toBe('rejected');
    expect(outcome.error).toMatchObject({ message: 'Polling timeout' });
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
    expect(deps.fetchImpl.mock.calls[0][1].signal.aborted).toBe(true);
    expect(success).not.toHaveBeenCalled();
  });

  it('polls queued, processing, calibrating, then success at one timer per task', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    const success = vi.fn();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-6' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'queued' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'processing' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'calibrating' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController({ ...deps, onSuccess: success });
    const pending = controller.runProtectedAction('recalibrate', 'view-6');
    await vi.runOnlyPendingTimersAsync();
    await vi.advanceTimersByTimeAsync(3000);
    await vi.advanceTimersByTimeAsync(3000);
    await vi.advanceTimersByTimeAsync(3000);
    await pending;

    expect(deps.fetchImpl.mock.calls.filter(([, init]) => init?.method !== 'POST')).toHaveLength(4);
    expect(success).toHaveBeenCalledTimes(1);
  });

  it('accepts an HTTP 200 POST when the response body code is 202', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(200, { code: 202, data: { task_id: 'task-http-200' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'success' } }));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('resummarize', 'view-http-200')).resolves.toMatchObject({
      data: { status: 'success' },
    });
  });

  it('treats HTTP 200 body code 500 failed as a terminal failure', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-7' } }))
      .mockResolvedValueOnce(response(200, { code: 500, data: { status: 'failed' } }));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('resummarize', 'view-7')).rejects.toThrow('failed');
  });

  it('fails explicitly when a polling response is not JSON', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-non-json' } }))
      .mockResolvedValueOnce({ status: 200, ok: true, json: vi.fn(async () => { throw new SyntaxError('bad json'); }) });
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('resummarize', 'view-non-json')).rejects.toThrow(
      'non-JSON polling response'
    );
  });

  it.each([
    { body: { data: { status: 'unknown' } }, message: 'unknown task status' },
    { body: { data: {} }, message: 'missing task status' },
  ])('rejects $message', async ({ body, message }) => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-8' } }))
      .mockResolvedValueOnce(response(200, body));
    const controller = api.createProtectedActionController(deps);

    await expect(controller.runProtectedAction('generate_notes', 'view-8')).rejects.toThrow(message);
  });

  it('stops after ten consecutive polling errors and does not overlap fetches', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-9' } }));
    for (let index = 0; index < 10; index += 1) {
      deps.fetchImpl.mockRejectedValueOnce(new Error(`poll-${index}`));
    }
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('recalibrate', 'view-9');
    for (let index = 0; index < 10; index += 1) await vi.advanceTimersByTimeAsync(3000);
    await expect(pending).rejects.toThrow('consecutive polling errors');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(11);
  });

  it('stops polling immediately after the one permitted 401 replay', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-poll-401' } }))
      .mockResolvedValueOnce(response(401, { detail: 'expired' }))
      .mockResolvedValueOnce(response(401, { detail: 'expired again' }));
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('generate_notes', 'view-poll-401');
    await flushPromises();
    for (let index = 0; index < 10; index += 1) await vi.advanceTimersByTimeAsync(3000);
    await expect(pending).rejects.toThrow('HTTP 401 after one replay');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(3);
  });

  it('enforces the 600000ms polling timeout before another request', async () => {
    let clock = 0;
    let timerCallback;
    const api = loadController();
    const deps = dependencies({
      now: () => clock,
      setTimeoutImpl: vi.fn((callback, delay) => {
        expect([3000, 600000]).toContain(delay);
        timerCallback = callback;
        return 1;
      }),
      clearTimeoutImpl: vi.fn(),
    });
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-timeout' } }))
      .mockResolvedValueOnce(response(200, { data: { status: 'queued' } }));
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('recalibrate', 'view-timeout');
    await flushPromises();
    clock = 600000;
    timerCallback();

    await expect(pending).rejects.toThrow('Polling timeout');
    expect(deps.fetchImpl).toHaveBeenCalledTimes(2);
  });

  it('aborts an unresolved polling fetch at the absolute 600000ms deadline', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl
      .mockResolvedValueOnce(response(202, { code: 202, data: { task_id: 'task-unresolved-poll' } }))
      .mockImplementationOnce(() => new Promise(() => {}));
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('recalibrate', 'view-unresolved-poll');
    let rejection;
    pending.catch((error) => { rejection = error; });
    await flushPromises();
    expect(deps.fetchImpl).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(600000);
    await flushPromises();

    expect(rejection).toMatchObject({ message: 'Polling timeout' });
    expect(deps.fetchImpl).toHaveBeenCalledTimes(2);
    expect(deps.fetchImpl.mock.calls[1][1].signal.aborted).toBe(true);
  });

  it('aborts private POST and polling when pagehide fires', async () => {
    vi.useFakeTimers();
    const api = loadController();
    const listeners = {};
    const deps = dependencies({
      eventTarget: { addEventListener: vi.fn((name, fn) => { listeners[name] = fn; }), removeEventListener: vi.fn() },
    });
    let rejectFetch;
    deps.fetchImpl.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFetch = reject; }));
    const controller = api.createProtectedActionController(deps);
    const pending = controller.runProtectedAction('recalibrate', 'view-10');
    listeners.pagehide();
    rejectFetch(new DOMException('aborted', 'AbortError'));
    await expect(pending).rejects.toThrow('aborted');
    expect(deps.eventTarget.addEventListener).toHaveBeenCalledWith('pagehide', expect.any(Function));
  });

  it('requires auth, fetch, and prompt dependencies with a stable error', () => {
    const api = loadController();
    expect(() => api.createProtectedActionController({})).toThrow('Protected action dependencies missing');
  });

  it('converges immediately on code=200 already_exists without invoking onAccepted or polling', async () => {
    const api = loadController();
    const onSuccess = vi.fn();
    const onAccepted = vi.fn();
    const onPoll = vi.fn();
    const alreadyExistsBody = {
      code: 200,
      message: '详细笔记已存在',
      data: { view_token: 'view-already-exists', status: 'already_exists' },
    };
    const deps = dependencies({ onSuccess });
    deps.fetchImpl.mockResolvedValueOnce(response(200, alreadyExistsBody));
    const controller = api.createProtectedActionController(deps);

    const result = await controller.runProtectedAction('generate_notes', 'view-already-exists', {
      onAccepted,
      onPoll,
    });

    expect(result).toEqual(alreadyExistsBody);
    expect(onAccepted).not.toHaveBeenCalled();
    expect(onPoll).not.toHaveBeenCalled();
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(onSuccess).toHaveBeenCalledWith({ taskId: null, body: alreadyExistsBody });
    expect(deps.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it.each([
    {
      status: 400,
      expectedMessage: 'POST HTTP 400',
      body: {
        detail: '缓存中没有转录数据，无法生成详细笔记',
        error_code: 'notes_transcript_missing',
      },
    },
    {
      status: 409,
      expectedMessage: 'HTTP 409',
      body: {
        detail: '详细笔记依赖已生成的章节层，请先生成章节后再重试',
        error_code: 'notes_chapters_required',
      },
    },
    {
      status: 503,
      expectedMessage: 'POST HTTP 503',
      body: {
        detail: '任务处理已达上限，请稍后重试',
        error_code: 'task_capacity_reached',
      },
    },
  ])('attaches status, errorCode, and detail to HTTP $status JSON errors while keeping message format', async ({
    status,
    expectedMessage,
    body,
  }) => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce(response(status, body));
    const controller = api.createProtectedActionController(deps);

    let caught;
    try {
      await controller.runProtectedAction('generate_notes', 'view-error-detail');
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(Error);
    expect(caught.message).toBe(expectedMessage);
    expect(caught.status).toBe(status);
    expect(caught.errorCode).toBe(body.error_code);
    expect(caught.detail).toBe(body.detail);
  });

  it('preserves status and fallback POST HTTP message when non-2xx body is not JSON', async () => {
    const api = loadController();
    const deps = dependencies();
    deps.fetchImpl.mockResolvedValueOnce({
      status: 502,
      ok: false,
      json: vi.fn(async () => { throw new SyntaxError('invalid json'); }),
    });
    const controller = api.createProtectedActionController(deps);

    let caught;
    try {
      await controller.runProtectedAction('resummarize', 'view-non-json-error');
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(Error);
    expect(caught.message).toBe('POST HTTP 502');
    expect(caught.status).toBe(502);
    expect(caught.errorCode).toBeUndefined();
    expect(caught.detail).toBeUndefined();
  });
});
