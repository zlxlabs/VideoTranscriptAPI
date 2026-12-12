import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { JSDOM } from 'jsdom';
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { installI18n } from './install-i18n.js';

const require = createRequire(import.meta.url);
const authStoragePath = require.resolve('../static/js/auth-storage.js');
const appPath = require.resolve('../static/js/app.js');
const appSource = readFileSync(
  fileURLToPath(new URL('../static/js/app.js', import.meta.url)),
  'utf8'
);
const indexSource = readFileSync(
  fileURLToPath(new URL('../static/index.html', import.meta.url)),
  'utf8'
);

let dom;
let authStorage;

function loadAuthStorage() {
  delete require.cache[authStoragePath];
  return require(authStoragePath);
}

function loadApp() {
  delete require.cache[appPath];
  return require(appPath);
}

function installDom() {
  dom = new JSDOM('<!doctype html>', { url: 'https://vta.test/' });
  globalThis.window = dom.window;
  globalThis.localStorage = dom.window.localStorage;
  globalThis.sessionStorage = dom.window.sessionStorage;
  globalThis.StorageEvent = dom.window.StorageEvent;
  authStorage = loadAuthStorage();
  installI18n(dom.window);
}

function uninstallDom() {
  dom?.window.close();
  delete globalThis.window;
  delete globalThis.document;
  delete globalThis.localStorage;
  delete globalThis.sessionStorage;
  delete globalThis.StorageEvent;
  delete globalThis.VideoTranscriptAuthStorage;
  vi.restoreAllMocks();
}

beforeEach(installDom);
afterEach(uninstallDom);

describe('source link protocol allowlist', () => {
  it('builds an anchor only for http and https sources', () => {
    globalThis.document = dom.window.document;
    const anchor = authStorage.renderSourceLink('https://example.com/watch?v=1', 'Open source');
    expect(anchor.tagName).toBe('A');
    expect(anchor.getAttribute('href')).toBe('https://example.com/watch?v=1');
    expect(anchor.textContent).toBe('Open source');

    const plain = authStorage.renderSourceLink('javascript:void(0)', 'Open source');
    expect(plain.tagName).toBe('SPAN');
    expect(plain.getAttribute('href')).toBeNull();
    expect(plain.textContent).toBe('javascript:void(0)');
    expect(authStorage.isHttpSourceUrl('data:text/plain,hello')).toBe(false);
    expect(authStorage.isHttpSourceUrl('file:///tmp/local-media')).toBe(false);
    expect(authStorage.renderSourceLink('', 'Open source')).toBeNull();
  });
});

describe('auth token encoding', () => {
  it('round-trips Base64 + reverse with the required suffix', () => {
    const encoded = authStorage.encodeAuthToken('token-中文');
    expect(encoded).toBeTypeOf('string');
    expect(encoded).not.toContain('token-中文');
    expect(authStorage.decodeAuthToken(encoded)).toBe('token-中文');
  });

  it('rejects corrupted payloads and suffix tampering as absent', () => {
    expect(authStorage.decodeAuthToken('not-base64')).toBeNull();
    const encoded = authStorage.encodeAuthToken('secret');
    const reversed = encoded.split('').reverse().join('');
    const bytes = Buffer.from(reversed, 'base64');
    const tampered = Buffer.from(bytes.toString('utf8').replace('vta_encrypt_key_2024', 'wrong_suffix')).toString('base64');
    expect(authStorage.decodeAuthToken(tampered.split('').reverse().join(''))).toBeNull();
  });
});

describe('auth token storage contract', () => {
  it('uses canonical vta_bearer_token before all legacy aliases', () => {
    localStorage.setItem('api_key', 'legacy-api');
    localStorage.setItem('vta_api_key_persist', 'legacy-persist');
    sessionStorage.setItem('vta_api_key', 'legacy-session');
    authStorage.writeAuthToken('canonical-token', { remember: true });
    expect(localStorage.getItem('vta_bearer_token')).toBeTypeOf('string');
    expect(authStorage.readAuthToken()).toBe('canonical-token');
  });

  it('falls back in api_key, persisted, session priority when migration is not sealed', () => {
    localStorage.setItem('api_key', 'legacy-api');
    localStorage.setItem('vta_api_key_persist', 'legacy-persist');
    sessionStorage.setItem('vta_api_key', 'legacy-session');
    expect(authStorage.readAuthToken()).toBe('legacy-api');
    localStorage.removeItem('api_key');
    expect(authStorage.readAuthToken()).toBe('legacy-persist');
    localStorage.removeItem('vta_api_key_persist');
    expect(authStorage.readAuthToken()).toBe('legacy-session');
  });

  it('writes canonical storage, removes aliases, and seals migration', () => {
    localStorage.setItem('api_key', 'legacy-api');
    localStorage.setItem('vta_api_key_persist', 'legacy-persist');
    sessionStorage.setItem('vta_api_key', 'legacy-session');
    expect(authStorage.writeAuthToken('chosen-token', { remember: true })).toBe(true);
    expect(localStorage.getItem('api_key')).toBeNull();
    expect(localStorage.getItem('vta_api_key_persist')).toBeNull();
    expect(sessionStorage.getItem('vta_api_key')).toBeNull();
    expect(localStorage.getItem('vta_auth_migration_v1')).toBe('1');
    expect(authStorage.readAuthToken()).toBe('chosen-token');
  });

  it('migrates the selected legacy alias and never resurrects old credentials', () => {
    localStorage.setItem('api_key', 'legacy-api');
    sessionStorage.setItem('vta_api_key', 'legacy-session');
    expect(authStorage.migrateAuthToken()).toBe('legacy-api');
    expect(authStorage.readAuthToken()).toBe('legacy-api');
    localStorage.removeItem('vta_bearer_token');
    expect(authStorage.readAuthToken()).toBeNull();
    localStorage.setItem('api_key', 'stale-after-migration');
    sessionStorage.setItem('vta_api_key', 'stale-session-after-migration');
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it.each([
    ['one legacy alias', ['api_key']],
    ['all legacy aliases', ['api_key', 'vta_api_key_persist', 'vta_api_key']],
  ])('migrates canonical first when canonical coexists with %s', (_label, aliases) => {
    const canonicalToken = 'canonical-before-migration';
    localStorage.setItem('vta_bearer_token', authStorage.encodeAuthToken(canonicalToken));
    for (const alias of aliases) {
      const storage = alias === 'vta_api_key' ? sessionStorage : localStorage;
      storage.setItem(alias, `stale-${alias}`);
    }

    expect(authStorage.migrateAuthToken()).toBe(canonicalToken);
    expect(authStorage.readAuthToken()).toBe(canonicalToken);
    expect(localStorage.getItem('api_key')).toBeNull();
    expect(localStorage.getItem('vta_api_key_persist')).toBeNull();
    expect(sessionStorage.getItem('vta_api_key')).toBeNull();
    expect(localStorage.getItem('vta_auth_migration_v1')).toBe('1');
  });

  it('clear seals aliases and removes canonical credentials', () => {
    authStorage.writeAuthToken('token-to-clear', { remember: true });
    expect(authStorage.clearAuthToken()).toBe(true);
    expect(authStorage.readAuthToken()).toBeNull();
    localStorage.setItem('api_key', 'old-after-clear');
    localStorage.setItem('vta_api_key_persist', 'old-persist-after-clear');
    sessionStorage.setItem('vta_api_key', 'old-session-after-clear');
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it('rejects control characters without persisting them', () => {
    expect(authStorage.writeAuthToken('bad\r\nBearer forged', { remember: true })).toBe(false);
    expect(localStorage.getItem('vta_bearer_token')).toBeNull();
    expect(authStorage.buildAuthHeaders()).toEqual({});
  });
});

describe('auth token snapshots and headers', () => {
  it('builds the unified Bearer header without exposing token in logs', () => {
    const token = 'secret-header-token';
    authStorage.writeAuthToken(token, { remember: true });
    expect(authStorage.buildAuthHeaders()).toEqual({ Authorization: `Bearer ${token}` });
    expect(authStorage.buildAuthHeaders({ 'X-Request': '1' })).toEqual({
      'X-Request': '1',
      Authorization: `Bearer ${token}`,
    });
  });

  it('compare-and-clears only when the current snapshot still matches', () => {
    authStorage.writeAuthToken('first-token', { remember: true });
    const snapshot = authStorage.snapshotAuthToken();
    authStorage.writeAuthToken('second-token', { remember: true });
    expect(authStorage.clearAuthTokenIfMatch(snapshot)).toBe(false);
    expect(authStorage.readAuthToken()).toBe('second-token');
    const current = authStorage.snapshotAuthToken();
    expect(authStorage.compareAndClearAuthToken(current)).toBe(true);
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it('reports canonical removal failure and preserves the current identity', () => {
    authStorage.writeAuthToken('persisted-clear-token', { remember: true });
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalRemoveItem = storagePrototype.removeItem;
    vi.spyOn(storagePrototype, 'removeItem').mockImplementation(function removeItem(key) {
      if (key === 'vta_bearer_token') {
        const error = new Error('blocked');
        error.name = 'SecurityError';
        throw error;
      }
      return originalRemoveItem.call(this, key);
    });

    expect(authStorage.clearAuthToken()).toBe(false);
    expect(authStorage.readAuthToken()).toBe('persisted-clear-token');
  });

  it('propagates clear failure through compare-and-clear', () => {
    authStorage.writeAuthToken('compare-clear-token', { remember: true });
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalRemoveItem = storagePrototype.removeItem;
    vi.spyOn(storagePrototype, 'removeItem').mockImplementation(function removeItem(key) {
      if (key === 'vta_bearer_token') {
        const error = new Error('blocked');
        error.name = 'SecurityError';
        throw error;
      }
      return originalRemoveItem.call(this, key);
    });

    expect(authStorage.clearAuthTokenIfMatch('compare-clear-token')).toBe(false);
    expect(authStorage.readAuthToken()).toBe('compare-clear-token');
  });

  it('reports legacy alias removal failure instead of claiming clear success', () => {
    authStorage.writeAuthToken('legacy-clear-token', { remember: true });
    localStorage.setItem('api_key', 'stale-legacy-token');
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalRemoveItem = storagePrototype.removeItem;
    vi.spyOn(storagePrototype, 'removeItem').mockImplementation(function removeItem(key) {
      if (key === 'api_key') {
        const error = new Error('blocked');
        error.name = 'SecurityError';
        throw error;
      }
      return originalRemoveItem.call(this, key);
    });

    expect(authStorage.clearAuthToken()).toBe(false);
  });

  it('reports migration marker write failure instead of claiming clear success', () => {
    authStorage.writeAuthToken('marker-clear-token', { remember: true });
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalSetItem = storagePrototype.setItem;
    vi.spyOn(storagePrototype, 'setItem').mockImplementation(function setItem(key, value) {
      if (key === 'vta_auth_migration_v1') {
        const error = new Error('blocked');
        error.name = 'SecurityError';
        throw error;
      }
      return originalSetItem.call(this, key, value);
    });

    expect(authStorage.clearAuthToken()).toBe(false);
  });

  it('does not clear a newer persisted canonical token before its storage event arrives', () => {
    localStorage.removeItem('vta_auth_migration_v1');
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalSetItem = storagePrototype.setItem;
    vi.spyOn(storagePrototype, 'setItem').mockImplementation(function setItem(key, value) {
      if (key === 'vta_auth_migration_v1') {
        const error = new Error('full');
        error.name = 'QuotaExceededError';
        throw error;
      }
      return originalSetItem.call(this, key, value);
    });
    expect(authStorage.writeAuthToken('old-memory-token')).toBe(true);
    vi.restoreAllMocks();

    const encodedNewToken = authStorage.encodeAuthToken('new-persisted-token');
    localStorage.setItem('vta_bearer_token', encodedNewToken);
    const oldSnapshot = authStorage.snapshotAuthToken();

    expect(oldSnapshot).toBe('old-memory-token');
    expect(authStorage.clearAuthTokenIfMatch(oldSnapshot)).toBe(false);
    expect(localStorage.getItem('vta_bearer_token')).toBe(encodedNewToken);
    expect(authStorage.decodeAuthToken(localStorage.getItem('vta_bearer_token')))
      .toBe('new-persisted-token');
  });

  it('keeps memory fallback compare-clear semantics when localStorage is unreadable', () => {
    const storagePrototype = Object.getPrototypeOf(localStorage);
    for (const method of ['getItem', 'setItem', 'removeItem']) {
      vi.spyOn(storagePrototype, method).mockImplementation(() => {
        const error = new Error('blocked');
        error.name = 'SecurityError';
        throw error;
      });
    }

    expect(authStorage.writeAuthToken('memory-only-token')).toBe(true);
    const snapshot = authStorage.snapshotAuthToken();
    expect(snapshot).toBe('memory-only-token');
    expect(authStorage.clearAuthTokenIfMatch(snapshot)).toBe(false);
    expect(authStorage.readAuthToken()).toBe('memory-only-token');
  });
});

describe('auth storage failure degradation', () => {
  it('falls back to memory on SecurityError and warns once without logging token', () => {
    const token = 'memory-only-secret';
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(Object.getPrototypeOf(localStorage), 'setItem').mockImplementation(() => {
      const error = new Error('blocked');
      error.name = 'SecurityError';
      throw error;
    });
    expect(authStorage.writeAuthToken(token, { remember: true })).toBe(true);
    expect(authStorage.readAuthToken()).toBe(token);
    authStorage.writeAuthToken(token, { remember: true });
    expect(warn).toHaveBeenCalledTimes(1);
    expect(warn.mock.calls.flat().join(' ')).not.toContain(token);
  });

  it('falls back to memory on QuotaExceededError', () => {
    vi.spyOn(Object.getPrototypeOf(localStorage), 'setItem').mockImplementation(() => {
      const error = new Error('full');
      error.name = 'QuotaExceededError';
      throw error;
    });
    expect(authStorage.writeAuthToken('quota-secret', { remember: true })).toBe(true);
    expect(authStorage.readAuthToken()).toBe('quota-secret');
  });

  it('does not resurrect persisted canonical after a failed replacement write', () => {
    expect(authStorage.writeAuthToken('persisted-canonical-a', { remember: true })).toBe(true);
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalSetItem = storagePrototype.setItem;
    vi.spyOn(storagePrototype, 'setItem').mockImplementation(function setItem(key, value) {
      if (key === 'vta_bearer_token') {
        const error = new Error('full');
        error.name = 'QuotaExceededError';
        throw error;
      }
      return originalSetItem.call(this, key, value);
    });

    expect(authStorage.writeAuthToken('memory-canonical-b', { remember: true })).toBe(true);
    expect(authStorage.readAuthToken()).toBe('memory-canonical-b');

    vi.restoreAllMocks();
    authStorage = loadAuthStorage();
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it('keeps the previous identity when persisted canonical cannot be cleared', () => {
    expect(authStorage.writeAuthToken('persisted-canonical-a', { remember: true })).toBe(true);
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalRemoveItem = storagePrototype.removeItem;
    vi.spyOn(storagePrototype, 'removeItem').mockImplementation(function removeItem(key) {
      if (key === 'vta_bearer_token') {
        const error = new Error('full');
        error.name = 'QuotaExceededError';
        throw error;
      }
      return originalRemoveItem.call(this, key);
    });

    expect(authStorage.writeAuthToken('memory-canonical-b', { remember: true })).toBe(false);
    expect(authStorage.readAuthToken()).toBe('persisted-canonical-a');
  });
});

describe('auth storage events and browser compatibility', () => {
  it('syncs a valid canonical storage event after memory fallback', () => {
    localStorage.removeItem('vta_auth_migration_v1');
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalSetItem = storagePrototype.setItem;
    vi.spyOn(storagePrototype, 'setItem').mockImplementation(function setItem(key, value) {
      if (key === 'vta_auth_migration_v1') {
        const error = new Error('full');
        error.name = 'QuotaExceededError';
        throw error;
      }
      return originalSetItem.call(this, key, value);
    });
    expect(authStorage.writeAuthToken('old-memory-token')).toBe(true);
    vi.restoreAllMocks();
    expect(authStorage.snapshotAuthToken()).toBe('old-memory-token');

    const encodedNewToken = authStorage.encodeAuthToken('new-canonical-token');
    localStorage.setItem('vta_bearer_token', encodedNewToken);
    window.dispatchEvent(new StorageEvent('storage', {
      key: 'vta_bearer_token',
      newValue: encodedNewToken,
    }));

    expect(authStorage.snapshotAuthToken()).toBe('new-canonical-token');
    expect(authStorage.clearAuthTokenIfMatch('old-memory-token')).toBe(false);
    expect(localStorage.getItem('vta_bearer_token')).toBe(encodedNewToken);
  });

  it('rejects a malformed canonical storage event while in memory fallback', () => {
    localStorage.removeItem('vta_auth_migration_v1');
    const storagePrototype = Object.getPrototypeOf(localStorage);
    const originalSetItem = storagePrototype.setItem;
    vi.spyOn(storagePrototype, 'setItem').mockImplementation(function setItem(key, value) {
      if (key === 'vta_auth_migration_v1') {
        const error = new Error('full');
        error.name = 'QuotaExceededError';
        throw error;
      }
      return originalSetItem.call(this, key, value);
    });
    expect(authStorage.writeAuthToken('old-memory-token')).toBe(true);
    vi.restoreAllMocks();

    localStorage.setItem('vta_bearer_token', 'corrupted-canonical-value');
    window.dispatchEvent(new StorageEvent('storage', {
      key: 'vta_bearer_token',
      newValue: 'corrupted-canonical-value',
    }));

    expect(authStorage.snapshotAuthToken()).toBeNull();
  });

  it('clears session aliases on storage events and does not revive stale credentials', () => {
    authStorage.migrateAuthToken('migrated-token');
    sessionStorage.setItem('vta_api_key', 'stale-session');
    window.dispatchEvent(new StorageEvent('storage', { key: 'vta_api_key', newValue: 'external' }));
    expect(sessionStorage.getItem('vta_api_key')).toBeNull();
    localStorage.removeItem('vta_bearer_token');
    localStorage.setItem('api_key', 'stale-api');
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it('exposes the same auth API on a browser global without CommonJS', () => {
    const source = readFileSync(fileURLToPath(new URL('../static/js/auth-storage.js', import.meta.url)), 'utf8');
    const context = { console, btoa, atob, setTimeout, clearTimeout };
    context.globalThis = context;
    vm.runInNewContext(source, context, { filename: 'auth-storage.js' });
    expect(context.VideoTranscriptAuthStorage).toBeDefined();
    expect(context.VideoTranscriptAuthStorage.buildAuthHeaders()).toEqual({});
  });
});

describe('homepage auth integration contract', () => {
  it('listens for every shared auth storage key and syncs the homepage token input', () => {
    expect(appSource).toContain("addEventListener('storage'");
    expect(appSource).toContain('AUTH_STORAGE_KEYS');
    expect(appSource).toContain("document.getElementById('bearer-token').value");
    expect(appSource).toContain('UIManager.updateSubmitButton()');
  });

  it('restores the real token and reports a failed homepage token save', () => {
    dom?.window.close();
    dom = new JSDOM(indexSource, { url: 'https://vta.test/' });
    globalThis.window = dom.window;
    globalThis.document = dom.window.document;
    globalThis.localStorage = dom.window.localStorage;
    globalThis.sessionStorage = dom.window.sessionStorage;
    globalThis.StorageEvent = dom.window.StorageEvent;
    dom.window.HTMLElement.prototype.scrollIntoView = vi.fn();
    authStorage = loadAuthStorage();
    installI18n(dom.window);
    authStorage.writeAuthToken('persisted-homepage-token', { remember: true });
    const app = loadApp();
    document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
    vi.spyOn(app.StorageManager, 'set').mockImplementation(() => false);
    const input = document.getElementById('bearer-token');
    input.value = 'new-homepage-token';
    input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));

    expect(input.value).toBe('persisted-homepage-token');
    expect(document.getElementById('status-content').textContent).toContain('访问令牌保存失败');

    input.value = '';
    input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    expect(input.value).toBe('persisted-homepage-token');
    expect(document.getElementById('status-content').textContent).toContain('访问令牌保存失败');
  });

  it('syncs the homepage token input after a shared storage event', () => {
    dom?.window.close();
    dom = new JSDOM(indexSource, { url: 'https://vta.test/' });
    globalThis.window = dom.window;
    globalThis.document = dom.window.document;
    globalThis.localStorage = dom.window.localStorage;
    globalThis.sessionStorage = dom.window.sessionStorage;
    globalThis.StorageEvent = dom.window.StorageEvent;
    dom.window.HTMLElement.prototype.scrollIntoView = vi.fn();
    authStorage = loadAuthStorage();
    installI18n(dom.window);
    authStorage.writeAuthToken('event-token-a', { remember: true });
    loadApp();
    document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));

    authStorage.writeAuthToken('event-token-b', { remember: true });
    dom.window.dispatchEvent(new dom.window.StorageEvent('storage', {
      key: authStorage.AUTH_STORAGE_KEYS.canonical,
      newValue: authStorage.encodeAuthToken('event-token-b'),
    }));

    expect(document.getElementById('bearer-token').value).toBe('event-token-b');
  });

  it('delegates token reads, writes, and clears to the shared auth module', () => {
    const app = loadApp();
    const key = 'vta_bearer_token';
    expect(app.StorageManager.get(key)).toBeNull();
    expect(app.StorageManager.set(key, 'homepage-token')).toBe(true);
    expect(authStorage.readAuthToken()).toBe('homepage-token');
    expect(app.StorageManager.get(key)).toBe('homepage-token');
    expect(app.StorageManager.remove(key)).toBe(true);
    expect(authStorage.readAuthToken()).toBeNull();
  });

  it('constructs API Authorization through buildAuthHeaders', async () => {
    const app = loadApp();
    authStorage.writeAuthToken('request-token', { remember: true });
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ code: 202, data: { task_id: 'task-1' } }),
    });
    await app.APIManager.submitTranscription('https://example.com/video', false);
    const [, request] = globalThis.fetch.mock.calls[0];
    expect(request.headers.Authorization).toBe('Bearer request-token');
    expect(appSource).toContain('authStorage.buildAuthHeaders()');
  });

  it('uses a cached token without an API-key prompt', async () => {
    const app = loadApp();
    authStorage.writeAuthToken('cached-token', { remember: true });
    const prompt = vi.spyOn(window, 'prompt').mockImplementation(() => {
      throw new Error('unexpected API-key prompt');
    });
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ code: 202, data: { task_id: 'task-2' } }),
    });
    await app.APIManager.submitTranscription('https://example.com/video', false);
    expect(prompt).not.toHaveBeenCalled();
  });

  it('loads auth-storage before app.js and has an explicit bootstrap failure path', () => {
    const authIndex = indexSource.indexOf('/static/js/auth-storage.js');
    const appIndex = indexSource.indexOf('/static/js/app.js');
    expect(authIndex).toBeGreaterThanOrEqual(0);
    expect(authIndex).toBeLessThan(appIndex);
    expect(appSource).toContain('VideoTranscriptAuthStorage');
    expect(appSource).toContain('web.transcript.auth_module_failed');
    expect(appSource).toContain('disableProtectedActions');
  });

  it('fails closed when the shared auth script is unavailable', async () => {
    const app = loadApp();
    globalThis.document = dom.window.document;
    dom.window.document.body.innerHTML = `
      <button id="submit-btn"><span class="btn-icon"></span><span class="btn-text"></span></button>
      <input id="bearer-token">
      <div id="status-container"><div id="status-content"></div></div>
    `;
    dom.window.HTMLElement.prototype.scrollIntoView = vi.fn();
    delete globalThis.VideoTranscriptAuthStorage;
    app.disableProtectedActions();
    expect(document.getElementById('submit-btn').disabled).toBe(true);
    expect(document.getElementById('bearer-token').disabled).toBe(true);
    expect(document.getElementById('status-content').textContent).toContain(
      '安全错误：统一鉴权模块加载失败，已禁用受保护操作'
    );
    expect(app.StorageManager.get('vta_bearer_token')).toBeNull();
    expect(app.StorageManager.set('vta_bearer_token', 'must-not-persist')).toBe(false);
    await expect(
      app.APIManager.submitTranscription('https://example.com/video', false)
    ).rejects.toThrow('安全错误：统一鉴权模块加载失败，已禁用受保护操作');
  });

  it('keeps URL preview escaping and removes the legacy token implementation', () => {
    expect(appSource).toContain('escapeHTML(result.url)');
    expect(appSource).toContain('escapeHTML(result.display)');
    expect(appSource).not.toContain('simpleEncrypt(value)');
    expect(appSource).not.toContain('simpleDecrypt(value)');
  });
});
