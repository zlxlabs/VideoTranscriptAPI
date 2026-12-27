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
import os
import socket
import tempfile
import time
from typing import NamedTuple, Optional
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


# ---------------------------------------------------------------------------
# Download write boundary (#443 #454)
#
# 一次下载的绝对截止从“下载开始”那一刻起算，建连、等待下一块数据、重定向、
# 刷新与调用方已有的重试循环全部共用同一个预算；字节上限在字节落盘之前判定。
# 这两件事只在这里判定一次，下载器不再各自维护一套。
# ---------------------------------------------------------------------------

# 整次下载的总预算（秒），故意不做按平台的独立配置项。
DOWNLOAD_DEADLINE_SECONDS = 1800.0
# 单次连接/单次读空闲的上限；两者都会被剩余预算进一步收紧。
DOWNLOAD_CONNECT_TIMEOUT_SECONDS = 30.0
DOWNLOAD_READ_TIMEOUT_SECONDS = 300.0
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
# 与 config.example.jsonc 的 storage.max_download_size_mb 默认值一致。
DEFAULT_MAX_DOWNLOAD_SIZE_MB = 4096

# 媒体 CDN 会对无可识别浏览器 UA 的请求返回 403（#601）。所有媒体下载/探测
# 请求经由 media_download_headers 在这一处统一补齐，新增下载器不必各自抄。
DEFAULT_MEDIA_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 失败可见性：被拒绝/中止的下载必须留下可 grep 的短码字面量。
SIZE_LIMIT_LOG_CODE = "download-size-limit-exceeded"
DEADLINE_LOG_CODE = "download-deadline-exceeded"


class DownloadAbortedError(RuntimeError):
    """A download was stopped by the shared write boundary."""


class DownloadReadError(DownloadAbortedError):
    """A response failed after connection; sending again is unsafe."""


class DownloadSizeLimitExceeded(DownloadAbortedError):
    """Writing the next block would pass the configured per-file byte limit."""


class DownloadDeadlineExceeded(DownloadAbortedError):
    """The absolute deadline measured from the download start has passed."""


class DownloadOutcome(NamedTuple):
    """What one managed download actually wrote and what the server declared."""

    written: int
    expected: Optional[int]
    temporary_path: str


def max_download_bytes_from_config(config: Optional[dict]) -> int:
    """`storage.max_download_size_mb` 的唯一读取点；返回字节数，0 表示不限。"""
    max_mb = (config or {}).get("storage", {}).get(
        "max_download_size_mb", DEFAULT_MAX_DOWNLOAD_SIZE_MB
    )
    return int(max_mb or 0) * 1024 * 1024


def check_written_bytes(source: str, written: int, max_bytes: int) -> None:
    """字节上限的唯一判定点：超限立即留日志并中止。"""
    if max_bytes and written > max_bytes:
        logger.warning(
            f"{SIZE_LIMIT_LOG_CODE} source={source} written={written} limit={max_bytes}"
        )
        raise DownloadSizeLimitExceeded(
            f"{SIZE_LIMIT_LOG_CODE}: source={source} written={written} limit={max_bytes}"
        )


class DownloadBudget:
    """一次下载的绝对截止；调用方在开始下载时创建，所有重试/刷新共用。"""

    def __init__(self, seconds: float = DOWNLOAD_DEADLINE_SECONDS):
        self.seconds = float(seconds)
        self.deadline = time.monotonic() + self.seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def ensure(self, source: str = "http") -> None:
        """截止已过就留日志并中止；未过则直接返回。"""
        if self.expired():
            logger.warning(
                f"{DEADLINE_LOG_CODE} source={source} budget={self.seconds:.0f}s"
            )
            raise DownloadDeadlineExceeded(
                f"{DEADLINE_LOG_CODE}: source={source} budget={self.seconds:.0f}s"
            )

    def request_timeout(self, source: str = "http") -> tuple:
        """(connect, read) 超时，被剩余预算收紧，因此等待下一块不会越过截止。"""
        self.ensure(source)
        remaining = self.remaining()
        return (
            min(DOWNLOAD_CONNECT_TIMEOUT_SECONDS, remaining),
            min(DOWNLOAD_READ_TIMEOUT_SECONDS, remaining),
        )


def _declared_body_length(response) -> Optional[int]:
    """Content-Length 描述的字节数；编码后的响应体不参与比较。"""
    content_encoding = response.headers.get("Content-Encoding", "") or ""
    if content_encoding.strip() and content_encoding.strip().lower() != "identity":
        return None
    content_length = response.headers.get("Content-Length")
    if content_length is None:
        return None
    return int(content_length)


def _discard_partial_file(path: str, source: str) -> None:
    """删除中止下载留下的部分文件（可能尚未创建）。"""
    logger.warning(f"download-partial-file-discarded source={source} path={path}")
    try:
        os.unlink(path)
    except FileNotFoundError:
        return


def media_download_headers(headers: Optional[dict] = None) -> dict:
    """媒体下载/HEAD 探测请求头：缺省补齐浏览器 UA，显式值原样保留（含大小写）。"""
    merged = requests.structures.CaseInsensitiveDict(headers or {})
    if "User-Agent" not in merged:
        merged["User-Agent"] = DEFAULT_MEDIA_USER_AGENT
    return dict(merged)


def download_to_path(
    url: str,
    path: str,
    *,
    budget: DownloadBudget,
    max_bytes: int = 0,
    headers: Optional[dict] = None,
    source: str = "http",
    trusted_origin: Optional[str] = None,
) -> DownloadOutcome:
    """把 HTTP 响应体写进目标目录的临时文件，返回临时路径供调用方发布。

    这里集中管理响应生命周期（任何退出路径都关闭响应）、写前字节计数和
    绝对截止；超限或超时立即中止、关闭响应并删除部分文件，然后把
    ``DownloadSizeLimitExceeded`` / ``DownloadDeadlineExceeded`` 上抛。
    """
    written = 0
    expected: Optional[int] = None
    temporary_path = None
    try:
        response = managed_request(
            "GET",
            url,
            headers=media_download_headers(headers),
            stream=True,
            timeout=budget.request_timeout(source),
            trusted_origin=trusted_origin,
        )
        try:
            response.raise_for_status()
            expected = _declared_body_length(response)
            if expected is not None:
                check_written_bytes(source, expected, max_bytes)
            fd, temporary_path = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".download-", suffix=os.path.splitext(path)[1])
            with os.fdopen(fd, "wb") as handle:
                chunks = iter(response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE))
                while True:
                    budget.ensure(source)
                    try:
                        chunk = next(chunks)
                    except StopIteration:
                        break
                    except requests.exceptions.RequestException as exc:
                        if budget.expired():
                            budget.ensure(source)
                        raise DownloadReadError("download-read-failed") from exc
                    if not chunk:
                        continue
                    check_written_bytes(source, written + len(chunk), max_bytes)
                    budget.ensure(source)
                    handle.write(chunk)
                    written += len(chunk)
            budget.ensure(source)
        finally:
            response.close()
        outcome = DownloadOutcome(written, expected, temporary_path)
        temporary_path = None
    except requests.exceptions.Timeout:
        # 读空闲被剩余预算截断：此时截止已过，按截止中止而不是普通网络超时。
        if budget.expired():
            budget.ensure(source)
        raise
    finally:
        if temporary_path is not None:
            _discard_partial_file(temporary_path, source)
    return outcome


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


def _origin(url: str) -> tuple:
    """Return the scheme, case-insensitive host and effective port."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, (parsed.hostname or "").lower(), port


def _verified_ips(url: str, trusted_origin: Optional[str] = None) -> list:
    """Resolve and validate a destination, or resolve an exact trusted origin."""
    if trusted_origin is not None and _origin(url) == _origin(trusted_origin):
        parsed = urlparse(url)
        try:
            addr_infos = socket.getaddrinfo(
                parsed.hostname, _origin(url)[2], socket.AF_UNSPEC, socket.SOCK_STREAM
            )
        except socket.gaierror:
            _reject(url, "dns resolution failed")
        ips = list(dict.fromkeys(info[4][0] for info in addr_infos))
    else:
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
    trusted_origin = kwargs.pop("trusted_origin", None)
    headers = requests.structures.CaseInsensitiveDict(kwargs.pop("headers", {}) or {})
    cookies = kwargs.pop("cookies", None)
    proxies = kwargs.pop("proxies", {}) or {}
    current = url
    request_args = {key: kwargs.pop(key) for key in ("json", "data", "params", "files", "auth") if key in kwargs}
    with requests.Session() as session:
        if cookies:
            session.cookies.update(cookies)
        for hop in range(MAX_OUTBOUND_REDIRECTS + 1):
            prepared = session.prepare_request(requests.Request(method.upper(), current, headers=headers, **request_args))
            current = prepared.url
            scheme, hostname = _scheme_and_host(current)
            if official_webhook and (scheme != "https" or hostname.lower() not in OFFICIAL_WEBHOOK_HOSTS):
                _reject(current, "webhook destination is not an official https host")
            ips = (_verified_ips(current, trusted_origin=trusted_origin)
                   if trusted_origin is not None else _verified_ips(current))
            settings = session.merge_environment_settings(prepared.url, proxies.copy(), kwargs.get("stream"), kwargs.get("verify"), kwargs.get("cert"))
            proxy = requests.utils.select_proxy(prepared.url, settings.get("proxies", {}))
            if proxy and urlparse(proxy).scheme.lower() not in ("http", "https"):
                _reject(current, "unsupported proxy scheme")
            if proxy:
                proxy_url = urlparse(proxy)
                proxy_host = proxy_url.hostname or ""
                if ":" in proxy_host:
                    proxy_host = f"[{proxy_host}]"
                if proxy_url.port is not None:
                    proxy_host += f":{proxy_url.port}"
                logger.debug(f"outbound proxy={proxy_url.scheme}://{proxy_host}")
            send_kwargs = dict(kwargs)
            send_kwargs.update(settings)
            original_url = prepared.url
            for index, ip in enumerate(ips):
                prepared.url = original_url
                adapter = PinnedIPHTTPAdapter(hostname=hostname, pinned_ip=ip, is_https=scheme == "https", max_retries=retry or 0)
                try:
                    response = adapter.send(prepared, **send_kwargs)
                    break
                except (requests.exceptions.ConnectionError, requests.exceptions.ConnectTimeout) as exc:
                    from urllib3.exceptions import ProtocolError, ReadTimeoutError
                    cause = exc.args[0] if exc.args else None
                    if (kwargs.get("stream") and method.upper() == "GET"
                            and isinstance(cause, (ProtocolError, ReadTimeoutError))):
                        raise DownloadReadError("download-read-failed") from exc
                    if (not kwargs.get("stream") or method.upper() != "GET"
                            or isinstance(exc, requests.exceptions.SSLError)
                            or index == len(ips) - 1):
                        raise
                    logger.warning(f"download-connection-candidate-failed address={ip} trying_next=true")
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
                target_host = (new.hostname or "").lower().encode("idna").decode("ascii")
                for cookie in list(session.cookies):
                    domain = cookie.domain.lstrip(".").lower()
                    matches = bool(domain) and (target_host == domain or
                        (cookie.domain_specified and target_host.endswith("." + domain)))
                    if not matches:
                        session.cookies.clear(cookie.domain, cookie.path, cookie.name)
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
