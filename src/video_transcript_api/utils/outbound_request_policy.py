"""Managed outbound HTTP entry.

Every external http(s) call that this process originates for short-link
expansion, page fetches, and media downloads goes through ``managed_request``.
The function resolves the real hostname, runs the existing URL safety check,
pins the connection to an address that check already verified, and follows
redirects itself so each hop repeats the same check. A refused destination is
never retried as a plain direct connection.

Notification webhooks use the narrower official-host check in this module
instead of the generic pin path: the only channels are WeCom and Feishu, and
their senders live in an external package.
"""

from contextlib import contextmanager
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
    logger.warning(f"outbound-request-rejected url={url} reason={reason}")
    raise OutboundRequestRejected(
        f"outbound-request-rejected: {reason}: {url}"
    )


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
    except URLValidationError as exc:
        _reject(url, str(exc))
    if not ips:
        _reject(url, "dns resolution failed")
    return list(ips)


def _dispatch_once(method: str, url: str, **kwargs) -> requests.Response:
    """Send one hop to a verified address with redirects disabled."""
    scheme, hostname = _scheme_and_host(url)
    pinned_ips = _verified_ips(url)

    headers = kwargs.pop("headers", None)
    cookies = kwargs.pop("cookies", None)
    kwargs.pop("allow_redirects", None)

    session = requests.Session()
    try:
        prepared = session.prepare_request(
            requests.Request(method.upper(), url, headers=headers, cookies=cookies)
        )
        original_url = prepared.url
        normalized_host = urlparse(original_url).hostname or hostname

        settings = session.merge_environment_settings(
            prepared.url,
            {},
            kwargs.get("stream"),
            kwargs.get("verify"),
            kwargs.get("cert"),
        )
        send_kwargs = dict(kwargs)
        send_kwargs.update(settings)
        # 适配器的 send 不识别 allow_redirects。显式传 False 时由这里消费掉，
        # 表示调用方要求不跟随跳转；没传时保留缺省，避免改变既有下载调用的
        # 参数形态。跳转本身仍由 managed_request 逐跳重发。
        if send_kwargs.get("allow_redirects") is False:
            send_kwargs.pop("allow_redirects")

        last_error = None
        for candidate_ip in pinned_ips:
            prepared.url = original_url
            adapter = PinnedIPHTTPAdapter(
                hostname=normalized_host,
                pinned_ip=candidate_ip,
                is_https=(scheme == "https"),
            )
            session.mount(f"{scheme}://", adapter)
            try:
                return adapter.send(prepared, **send_kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
                last_error = exc
        raise last_error
    finally:
        session.close()


def managed_request(method: str, url: str, **kwargs) -> requests.Response:
    """Send ``method`` to ``url`` through the single outbound policy.

    Redirects are never followed by the HTTP library. Each ``Location`` is
    joined against the current hop and sent through this function again, so
    every hop is re-validated and re-pinned. The hop budget is
    ``MAX_OUTBOUND_REDIRECTS``.

    Raises:
        OutboundRequestRejected: the destination, or any redirect hop, failed
            the shared URL safety check, used a non-http(s) scheme, or could
            not be resolved.
        requests.RequestException: every verified address failed to connect.
    """
    current = url
    for _hop in range(MAX_OUTBOUND_REDIRECTS + 1):
        response = _dispatch_once(method, current, **kwargs)
        if not response.is_redirect:
            return response
        location = response.headers.get("Location")
        if kwargs.get("stream"):
            response.close()
        if not location:
            _reject(current, "redirect without location")
        nxt = urljoin(current, location)
        _scheme_and_host(nxt)
        current = nxt
        method = "GET" if method.upper() == "HEAD" else method
    _reject(url, f"redirect budget {MAX_OUTBOUND_REDIRECTS} exhausted")


def assert_official_webhook(url: str) -> str:
    """Re-check a notification webhook immediately before it is sent.

    Only the official WeCom and Feishu hosts are accepted. The hostname must
    resolve, and every resolved address must be a public address. Failure
    raises ``OutboundRequestRejected`` and the caller must not post.

    Returns the hostname that passed the check.
    """
    _scheme, hostname = _scheme_and_host(url)
    if hostname.lower() not in OFFICIAL_WEBHOOK_HOSTS:
        _reject(url, "webhook host is not an official notification host")
    _verified_ips(url)
    return hostname.lower()


@contextmanager
def guarded_requests_post(requests_module):
    """Wrap ``requests.post`` so a webhook redirect is never followed.

    The external notifier posts directly and follows redirects by default.
    A 3xx whose Location host is not an official notification host is turned
    into a failed API body here, and the redirect target is not requested.
    """
    original = requests_module.post

    def _post(url, **kwargs):
        kwargs["allow_redirects"] = False
        response = original(url, **kwargs)
        status = getattr(response, "status_code", None)
        if status in (301, 302, 303, 307, 308):
            target = urljoin(str(url), response.headers.get("Location", ""))
            host = (urlparse(target).hostname or "").lower()
            if host not in OFFICIAL_WEBHOOK_HOSTS:
                logger.warning(
                    f"outbound-request-rejected url={target} "
                    "reason=webhook redirect left official hosts"
                )
                response.status_code = 200
                response._content = b'{"errcode": -1, "code": -1}'
                response.headers["Content-Type"] = "application/json"
        return response

    requests_module.post = _post
    try:
        yield
    finally:
        requests_module.post = original
