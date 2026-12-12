"""Managed outbound HTTP entry.

Every external http(s) call that this process originates for short-link
expansion, page fetches, and media downloads goes through ``managed_request``.
The function resolves the real hostname, runs the existing URL safety check,
pins the connection to an address that check already verified, and follows
redirects itself so each hop repeats the same check. A refused destination is
never retried as a plain direct connection.

Notification webhooks additionally require an official HTTPS host.
"""

from functools import partial
import time
from urllib.parse import urljoin, urlparse

import requests

from .logging import setup_logger
from .pinned_ip_adapter import PinnedIPHTTPAdapter
from .url_validator import (
    URLValidationError,
    validate_url_safe_with_ips,
)

logger = setup_logger("outbound_request_policy")

# Same hop budget URLParser already uses for short-link expansion.
MAX_OUTBOUND_REDIRECTS = 5

# Official notification hosts. Anything else is refused at send time.
OFFICIAL_WEBHOOK_HOSTS = frozenset({
    "qyapi.weixin.qq.com",
    "open.feishu.cn",
    "open.larksuite.com",
})


class OutboundRequestRejected(URLValidationError):
    """The outbound policy refused to send this request."""


def _reject(url: str, reason: str) -> None:
    """Log the grep-able refusal code and raise. Never returns."""
    parsed = urlparse(url)
    destination = f"{parsed.scheme}://{parsed.hostname or ''}"
    logger.warning(f"outbound-request-rejected destination={destination} reason={reason}")
    raise OutboundRequestRejected(f"outbound-request-rejected: {reason}: {destination}")


def _scheme_and_host(url: str) -> tuple:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        _reject(url, f"unsupported scheme '{scheme}'")
    hostname = parsed.hostname
    if not hostname:
        _reject(url, "missing hostname")
    return scheme, hostname


def _verified_ips(url: str) -> list:
    """Run the shared validator. DNS failure is a refusal, not a fallback."""
    try:
        _checked, ips = validate_url_safe_with_ips(url)
    except URLValidationError:
        _reject(url, "destination validation failed")
    if not ips:
        _reject(url, "dns resolution failed")
    return list(ips)


def managed_request(method: str, url: str, **kwargs) -> requests.Response:
    """Send each hop through validation and a pinned transport."""
    allow_redirects = kwargs.pop("allow_redirects", True)
    retry = kwargs.pop("retry", None)
    official_webhook = kwargs.pop("official_webhook", False)
    headers = requests.structures.CaseInsensitiveDict(kwargs.pop("headers", {}) or {})
    cookies = kwargs.pop("cookies", None)
    current = url
    request_args = {key: kwargs.pop(key) for key in ("json", "data", "params", "files", "auth") if key in kwargs}
    with requests.Session() as session:
        if cookies:
            session.cookies.update(cookies)
        for hop in range(MAX_OUTBOUND_REDIRECTS + 1):
            scheme, hostname = _scheme_and_host(current)
            if official_webhook and (scheme != "https" or hostname.lower() not in OFFICIAL_WEBHOOK_HOSTS):
                _reject(current, "webhook destination is not an official https host")
            ips = _verified_ips(current)
            prepared = session.prepare_request(requests.Request(method.upper(), current, headers=headers, **request_args))
            settings = session.merge_environment_settings(prepared.url, {}, kwargs.get("stream"), kwargs.get("verify"), kwargs.get("cert"))
            send_kwargs = dict(kwargs)
            send_kwargs.update(settings)
            adapter = PinnedIPHTTPAdapter(hostname=hostname, pinned_ip=ips[0], is_https=scheme == "https", max_retries=retry or 0)
            original_url = prepared.url
            try:
                response = adapter.send(prepared, **send_kwargs)
            finally:
                adapter.close()
            prepared.url = original_url
            if response.raw and getattr(response.raw, "_original_response", None):
                response.cookies.clear()
                requests.cookies.extract_cookies_to_jar(response.cookies, prepared, response.raw)
            session.cookies.update(response.cookies)
            request_args.pop("params", None)
            if not allow_redirects or not response.is_redirect:
                return response
            if hop == MAX_OUTBOUND_REDIRECTS:
                _reject(current, f"redirect budget {MAX_OUTBOUND_REDIRECTS} exhausted")
            target = urljoin(current, response.headers["Location"])
            old = urlparse(current)
            new = urlparse(target)
            if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
                request_args.pop("auth", None)
                for name in ("Authorization", "Cookie", "Proxy-Authorization"):
                    headers.pop(name, None)
            if response.status_code in (301, 302, 303) and method.upper() not in ("GET", "HEAD"):
                method = "GET"
                for key in ("json", "data", "files"):
                    request_args.pop(key, None)
                for name in ("Content-Length", "Content-Type", "Transfer-Encoding"):
                    headers.pop(name, None)
            if kwargs.get("stream"):
                response.close()
            current = target


def assert_official_webhook(url: str) -> str:
    """Re-check a notification webhook immediately before it is sent.

    Only the official WeCom and Feishu hosts are accepted. The hostname must
    resolve, and every resolved address must be a public address. Failure
    raises ``OutboundRequestRejected`` and the caller must not post.

    Returns the hostname that passed the check.
    """
    _scheme, hostname = _scheme_and_host(url)
    if _scheme != "https" or hostname.lower() not in OFFICIAL_WEBHOOK_HOSTS:
        _reject(url, "webhook host is not an official notification host")
    _verified_ips(url)
    return hostname.lower()


def managed_webhook_send(sender, webhook_url, data):
    """Send queued WeCom and Feishu payloads through the managed transport."""
    if getattr(sender, "secret", None):
        timestamp = int(time.time())
        data = dict(data, timestamp=str(timestamp), sign=sender._gen_sign(timestamp))
    response = managed_request("POST", webhook_url, json=data, timeout=sender.timeout,
                               official_webhook=True)
    response.raise_for_status()
    result = response.json()
    code = result.get("errcode", result.get("code", result.get("StatusCode")))
    return code == 0, None if code == 0 else "notification API returned an error"


def configure_webhook_sender(notifier):
    """Install the managed transport on the notifier instance used by its queues."""
    notifier.sender._send_request = partial(managed_webhook_send, notifier.sender)
