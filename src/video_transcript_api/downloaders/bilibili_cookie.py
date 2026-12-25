"""Optional in-memory CookieCloud refresh for Bilibili ``SESSDATA``.

Only the configured CookieCloud endpoint receives the UUID/password-derived
payload.  The downloader receives just the resulting ``SESSDATA`` value; raw
cookies, decrypted payloads and the CookieCloud password are never logged or
written to disk.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from typing import Optional

import requests
from Cryptodome.Cipher import AES

from ..utils.logging import setup_logger

logger = setup_logger("bilibili_cookie")

_sleep = time.sleep
_FAILURE_BACKOFF_SECONDS = 60.0
_REQUEST_TIMEOUT_SECONDS = 15.0
_MAX_SYNC_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = 0.1
_CLIENTS: dict[tuple, "CookieCloudClient"] = {}
_CLIENTS_LOCK = threading.Lock()


def _cookiecloud_endpoint(config: dict) -> str:
    """Build the standard /get/<uuid> endpoint without doubling a full URL."""
    root = config["url"].rstrip("/")
    suffix = f"/get/{config['uuid']}"
    return root if root.endswith(suffix) else root + suffix


def get_cookiecloud_client(config: dict) -> "CookieCloudClient":
    """Return the process-wide client for one complete CookieCloud config."""
    key = (
        _cookiecloud_endpoint(config),
        config["uuid"],
        config["password"],
        float(config["ttl_seconds"]),
    )
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = CookieCloudClient(config)
            _CLIENTS[key] = client
        return client


def reset_cookiecloud_clients() -> None:
    """Clear process-wide clients so tests never inherit credentials or TTLs."""
    with _CLIENTS_LOCK:
        _CLIENTS.clear()


def extract_sessdata(cookie: object) -> Optional[str]:
    """Extract only SESSDATA from a cookie string without retaining the rest."""
    if not isinstance(cookie, str):
        return None
    for item in cookie.split(";"):
        name, separator, value = item.strip().partition("=")
        if separator and name.strip() == "SESSDATA":
            value = value.strip()
            if value and not any(char in value for char in "\r\n;"):
                return value
            return None
    return None


def _evp_bytes_to_key(password: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """OpenSSL EVP_BytesToKey with MD5, a 32-byte key and a 16-byte IV."""
    material = b""
    previous = b""
    while len(material) < 48:
        previous = hashlib.md5(previous + password + salt).digest()
        material += previous
    return material[:32], material[32:48]


def decrypt_cookiecloud(encrypted: str, uuid: str, password: str) -> dict:
    """Decrypt CookieCloud's OpenSSL ``Salted__`` AES-256-CBC payload.

    CookieCloud first derives a 16-byte password as
    ``MD5(uuid + "-" + password).hexdigest()[:16]`` and then applies
    EVP_BytesToKey to that ASCII password and the eight-byte salt.
    """
    packed = base64.b64decode(encrypted, validate=True)
    if len(packed) < 32 or packed[:8] != b"Salted__" or len(packed) % 16:
        raise ValueError("invalid CookieCloud ciphertext framing")
    salt = packed[8:16]
    ciphertext = packed[16:]
    password_digest = hashlib.md5(
        f"{uuid}-{password}".encode("utf-8")
    ).hexdigest()[:16].encode("ascii")
    key, iv = _evp_bytes_to_key(password_digest, salt)
    plaintext = AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
    padding = plaintext[-1]
    if not 1 <= padding <= 16 or plaintext[-padding:] != bytes([padding]) * padding:
        raise ValueError("invalid CookieCloud plaintext padding")
    decoded = json.loads(plaintext[:-padding].decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("CookieCloud plaintext must be an object")
    return decoded


def _sessdata_from_cookiecloud(payload: dict) -> Optional[str]:
    cookie_data = payload.get("cookie_data")
    if not isinstance(cookie_data, dict):
        return None
    for domain, cookies in cookie_data.items():
        normalized_domain = str(domain).lower().lstrip(".")
        if not (
            normalized_domain == "bilibili.com"
            or normalized_domain.endswith(".bilibili.com")
        ):
            continue
        if not isinstance(cookies, list):
            continue
        for cookie in cookies:
            if not isinstance(cookie, dict) or cookie.get("name") != "SESSDATA":
                continue
            value = cookie.get("value")
            if isinstance(value, str) and value and not any(
                char in value for char in "\r\n;"
            ):
                return value
    return None


class CookieCloudClient:
    """TTL cache and single-flight synchronisation for one CookieCloud config."""

    def __init__(self, config: dict):
        self._url = _cookiecloud_endpoint(config)
        self._uuid = config["uuid"]
        self._password = config["password"]
        self._ttl_seconds = float(config["ttl_seconds"])
        self._condition = threading.Condition()
        self._syncing = False
        self._rejected_values: set[str] = set()
        self._invalidate_inflight = False
        self._forced_waiter_joined = False
        self._sessdata: Optional[str] = None
        self._expires_at = 0.0
        self._retry_after = 0.0
        self._last_forced_refresh = float("-inf")

    def get_sessdata(
        self, *, force_refresh: bool = False, rejected: Optional[str] = None
    ) -> Optional[str]:
        """Return cached SESSDATA, or synchronise once across concurrent callers.

        The condition variable keeps a single sync in flight; every network call
        and retry pause happens with the condition released. Forced refreshes
        accumulate rejected values so a stale CookieCloud response is never
        cached, while a newer session is never evicted by a late rejection.
        """
        rerun_after_invalidation = False
        with self._condition:
            if force_refresh:
                if rejected is not None:
                    self._rejected_values.add(rejected)
                    if (
                        self._sessdata is not None
                        and self._sessdata not in self._rejected_values
                    ):
                        return self._sessdata
                    if self._sessdata == rejected:
                        self._sessdata = None
                        self._expires_at = 0.0
                else:
                    if self._sessdata is not None:
                        self._rejected_values.add(self._sessdata)
                    self._sessdata = None
                    self._expires_at = 0.0
                    if self._syncing:
                        # Discard a sync that predates this parameterless forced
                        # refresh: it may be about to replay the rejected value.
                        self._invalidate_inflight = True
                        if time.monotonic() - self._last_forced_refresh < 300:
                            return None
                        rerun_after_invalidation = True
            waited = False
            while self._syncing:
                if not force_refresh and self._sessdata is not None:
                    return self._sessdata
                if force_refresh and not self._invalidate_inflight:
                    self._forced_waiter_joined = True
                waited = True
                self._condition.wait()
            if waited and not rerun_after_invalidation:
                return self._sessdata
            now = time.monotonic()
            if force_refresh:
                # 300s forced-refresh cooldown rate-limits CookieCloud calls only:
                # return current cache (None if cleared above, newer value otherwise).
                if now - self._last_forced_refresh < 300:
                    return self._sessdata
                if now < self._retry_after:
                    return self._sessdata
            elif self._sessdata is not None and now < self._expires_at:
                return self._sessdata
            elif now < self._retry_after:
                # Inside the failure backoff: keep serving what the cache holds.
                return self._sessdata
            self._syncing = True
        failure = None
        sessdata = None
        try:
            sessdata = self._sync_with_retry()
            if sessdata is None:
                raise ValueError("SESSDATA missing from CookieCloud payload")
        except Exception as exc:
            failure = exc
        with self._condition:
            now = time.monotonic()
            if self._invalidate_inflight:
                # A parameterless forced refresh arrived during this sync: drop
                # the result without caching a possibly rejected credential.
                self._invalidate_inflight = False
                self._forced_waiter_joined = False
                if now - self._last_forced_refresh < 300:
                    self._retry_after = now + _FAILURE_BACKOFF_SECONDS
                self._syncing = False
                self._condition.notify_all()
                return self._sessdata
            if failure is None and sessdata in self._rejected_values:
                self._retry_after = now + _FAILURE_BACKOFF_SECONDS
                logger.error(
                    "cookiecloud-still-serves-rejected-sessdata backoff_seconds=60"
                )
            elif failure is None:
                self._sessdata = sessdata
                self._expires_at = now + self._ttl_seconds
                self._retry_after = 0.0
                self._rejected_values.clear()
                if force_refresh or self._forced_waiter_joined:
                    self._last_forced_refresh = now
            else:
                if force_refresh or self._forced_waiter_joined:
                    self._sessdata = None
                    self._expires_at = 0.0
                self._retry_after = now + _FAILURE_BACKOFF_SECONDS
                # Log only the exception class: request errors carry credential URLs.
                logger.error(
                    "bilibili-cookiecloud-sync-failed "
                    f"error={type(failure).__name__} backoff_seconds=60 "
                    f"retained_cached_sessdata={self._sessdata is not None}"
                )
            self._forced_waiter_joined = False
            self._invalidate_inflight = False
            self._syncing = False
            self._condition.notify_all()
            return self._sessdata

    def _sync_with_retry(self) -> Optional[str]:
        """Sync once, retrying at most twice and only for transient transport errors."""
        for attempt in range(_MAX_SYNC_ATTEMPTS):
            try:
                return self._sync()
            except (requests.ConnectionError, requests.Timeout):
                if attempt == _MAX_SYNC_ATTEMPTS - 1:
                    raise
                _sleep(_RETRY_BACKOFF_SECONDS * (attempt + 1))

    def _sync(self) -> Optional[str]:
        response = requests.get(
            self._url,
            timeout=_REQUEST_TIMEOUT_SECONDS,
            verify=True,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise ValueError("CookieCloud redirect rejected")
        response.raise_for_status()
        body = response.json()
        encrypted = body.get("encrypted") if isinstance(body, dict) else body
        if not isinstance(encrypted, str) or not encrypted:
            raise ValueError("CookieCloud response has no encrypted payload")
        return _sessdata_from_cookiecloud(
            decrypt_cookiecloud(encrypted, self._uuid, self._password)
        )
