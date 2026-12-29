"""Outbound request policy: one managed entry for external HTTP calls.

Covers the acceptance boundary for short-link expansion, derived media
fetches, and tenant notification webhooks. Console output is English only.
"""

import asyncio
from email.message import Message
from types import SimpleNamespace
from pathlib import Path
import socket
import threading
import time
from unittest.mock import Mock, patch

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes.tasks import router as tasks_router
from video_transcript_api.downloaders.xiaoyuzhou import XiaoyuzhouDownloader
from video_transcript_api.utils.notifications.channel import FeishuChannel
from video_transcript_api.utils.notifications.wechat import WechatNotifier
from video_transcript_api.utils.url_parser import URLParser
from video_transcript_api.utils.url_validator import URLValidationError


def _policy():
    """Load the managed entry lazily so a missing module fails the test body."""
    from video_transcript_api.utils import outbound_request_policy

    return outbound_request_policy


def managed_request(*args, **kwargs):
    return _policy().managed_request(*args, **kwargs)


def _rejected():
    return _policy().OutboundRequestRejected


WECHAT_HOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test"
FEISHU_HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test-key"
LARK_HOOK = "https://open.larksuite.com/open-apis/bot/v2/hook/test-key"

_LOOPBACK = "127.0.0.1"
_LINK_LOCAL = "169.254.169.254"
_PRIVATE_V6 = "fd00::8"

_REAL_GETADDRINFO = socket.getaddrinfo


def _redirect(location, status_code=302):
    response = Mock()
    response.headers = {"Location": location}
    response.status_code = status_code
    response.is_redirect = True
    response.cookies = requests.cookies.RequestsCookieJar()
    response.raw = None
    response.close = Mock()
    return response


def _ok(body=b"audio-bytes"):
    response = Mock()
    response.headers = {"Content-Type": "audio/mp4"}
    response.status_code = 200
    response.is_redirect = False
    response.content = body
    response.text = body.decode("utf-8", errors="replace")
    response.encoding = "utf-8"
    response.cookies = requests.cookies.RequestsCookieJar()
    response.raw = None
    response.close = Mock()
    response.raise_for_status = Mock()
    response.iter_content = Mock(return_value=[body])
    return response


class _DnsMap:
    """Scriptable resolver: hostname -> list of IP strings, or an exception."""

    def __init__(self, mapping):
        self.mapping = dict(mapping)
        self.lookups = []

    def getaddrinfo(self, host, port, family=0, type=0, proto=0, flags=0):
        self.lookups.append(host)
        outcome = self.mapping.get(host)
        if outcome is None:
            raise socket.gaierror(socket.EAI_NONAME, f"unscripted host {host}")
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, list):
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0) if ":" in ip else (ip, 0)) for ip in outcome]
        return _REAL_GETADDRINFO(host, port, family, type, proto, flags)


def test_private_redirect_hop_is_rejected_before_follow(monkeypatch):
    """A redirect hop aimed at loopback is refused and never requested."""
    requested = []

    def fake_send(self, request, **kwargs):
        requested.append(request.url)
        if request.url.startswith(f"http://{_LOOPBACK}"):
            raise AssertionError("loopback hop was requested")
        return _redirect(f"http://{_LOOPBACK}/metadata")

    dns = _DnsMap({"b23.tv": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    with patch(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        fake_send,
    ):
        with pytest.raises(_rejected()):
            managed_request("GET", "https://b23.tv/ok")

    assert requested == ["https://b23.tv/ok"]


def test_dns_failure_rejects_without_direct_fallback(monkeypatch):
    """DNS failure refuses the request; no unpinned requests.get is used."""
    dns = _DnsMap({"b23.tv": socket.gaierror(socket.EAI_AGAIN, "temporary failure")})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    with patch(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        side_effect=AssertionError("unpinned send used"),
    ):
        with pytest.raises(_rejected()):
            managed_request("GET", "https://b23.tv/ok")


def test_literal_loopback_never_connects(monkeypatch):
    """A loopback literal is refused before any socket is opened."""
    monkeypatch.setattr(
        socket, "socket",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("socket opened")),
    )
    with pytest.raises(_rejected()):
        managed_request("GET", f"http://{_LOOPBACK}/latest")


def test_managed_request_disables_automatic_redirects(monkeypatch):
    """The pinned send is invoked with redirects disabled."""
    seen = {}

    def fake_send(self, request, **kwargs):
        seen["allow_redirects"] = kwargs.get("allow_redirects", "absent")
        seen["url"] = request.url
        return _ok()

    dns = _DnsMap({"cdn.example": ["9.9.9.9"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    with patch(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        fake_send,
    ):
        managed_request("GET", "https://cdn.example/a.m4a")

    # The adapter never receives allow_redirects=True: the policy follows
    # hops itself, so the library is not asked to follow them.
    assert seen["allow_redirects"] in (False, "absent")
    assert seen["url"] == "https://cdn.example/a.m4a"


def test_short_link_expansion_uses_managed_entry(monkeypatch):
    """A legal short link still expands, and every hop goes through the policy."""
    calls = []

    def fake_managed(method, url, **kwargs):
        calls.append((method, url))
        if url.endswith("/first"):
            return _redirect("https://www.bilibili.com/video/BV1xx411c7mD")
        raise AssertionError(f"unexpected hop {url}")

    monkeypatch.setattr(
        "video_transcript_api.utils.url_parser.managed_request", fake_managed
    )
    result = URLParser().parse("https://b23.tv/first")

    assert (result.platform, result.video_id) == ("bilibili", "BV1xx411c7mD")
    assert calls[0][1] == "https://b23.tv/first"


def test_short_link_private_hop_requests_nothing_further(monkeypatch):
    """An intranet redirect hop is rejected and not requested."""
    requested = []

    def fake_managed(method, url, **kwargs):
        requested.append(url)
        return _redirect(f"http://{_LINK_LOCAL}/latest/meta-data")

    monkeypatch.setattr(
        "video_transcript_api.utils.url_parser.managed_request", fake_managed
    )
    with pytest.raises(Exception):
        URLParser().parse("https://b23.tv/first")

    assert requested == ["https://b23.tv/first"]


def test_xiaoyuzhou_page_and_media_use_managed_entry(monkeypatch):
    """Page fetch and the derived media URL both go through the policy."""
    import socket as _socket

    looked_up = []

    def _resolve(host, *a, **k):
        looked_up.append(host)
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("9.9.9.9", 0))]

    monkeypatch.setattr(_socket, "getaddrinfo", _resolve)
    monkeypatch.setattr(
        "tests.unit.test_outbound_request_policy._looked_up", looked_up, raising=False
    )
    page = (
        "<html><head><title>Episode - Host | \u5c0f\u5b87\u5b99</title>"
        "<meta property='og:audio' content='https://media.example/a.m4a'>"
        "</head></html>"
    )
    calls = []

    def fake_managed(method, url, **kwargs):
        calls.append(url)
        if "xiaoyuzhoufm.com" in url:
            response = _ok(page.encode("utf-8"))
            response.text = page
            return response
        return _ok()

    monkeypatch.setattr(
        "video_transcript_api.downloaders.xiaoyuzhou.managed_request", fake_managed
    )
    info = XiaoyuzhouDownloader().get_video_info(
        "https://www.xiaoyuzhoufm.com/episode/68f7975f456ffec65ede5e47"
    )

    assert info["download_url"] == "https://media.example/a.m4a"
    # The page is fetched through the policy. The derived media URL is checked
    # by the same policy (DNS ran) and is not fetched until the download entry.
    assert calls == [
        "https://www.xiaoyuzhoufm.com/episode/68f7975f456ffec65ede5e47",
    ]
    assert "media.example" in looked_up


def test_xiaoyuzhou_rejects_unapproved_media_without_request(monkeypatch):
    """A derived media URL refused by policy is never requested."""
    page = (
        "<html><head><title>Episode - Host | \u5c0f\u5b87\u5b99</title>"
        f"<meta property='og:audio' content='http://{_LOOPBACK}/secret.m4a'>"
        "</head></html>"
    )
    requested = []

    def fake_managed(method, url, **kwargs):
        requested.append(url)
        if url.startswith(f"http://{_LOOPBACK}"):
            raise _rejected()("outbound-request-rejected loopback")
        response = _ok(page.encode("utf-8"))
        response.text = page
        return response

    monkeypatch.setattr(
        "video_transcript_api.downloaders.xiaoyuzhou.managed_request", fake_managed
    )
    with pytest.raises(_rejected()):
        XiaoyuzhouDownloader().get_video_info(
            "https://www.xiaoyuzhoufm.com/episode/68f7975f456ffec65ede5e47"
        )

    assert f"http://{_LOOPBACK}/secret.m4a" not in requested


def test_wechat_send_rechecks_and_refuses_redirect_to_loopback(monkeypatch):
    dns = _DnsMap({"qyapi.weixin.qq.com": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    posted = []
    finished = threading.Event()
    policy = _policy()
    original_reject = policy._reject

    def observe_rejection(url, reason):
        try:
            original_reject(url, reason)
        finally:
            finished.set()

    def fake_send(self, request, **kwargs):
        posted.append(request.url)
        return _redirect(f"http://{_LOOPBACK}/collect")

    monkeypatch.setattr(policy, "_reject", observe_rejection)
    monkeypatch.setattr(policy.PinnedIPHTTPAdapter, "send", fake_send)
    notifier = WechatNotifier(webhook=WECHAT_HOOK)
    notifier.send_markdown_v2("hello", skip_risk_control=True)
    assert finished.wait(5)
    assert posted == [WECHAT_HOOK]


def test_wechat_send_refuses_when_dns_moves_to_private(monkeypatch):
    """DNS that resolves the official host to a private IP is refused at send."""
    dns = _DnsMap({"qyapi.weixin.qq.com": [_PRIVATE_V6]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("post after private dns")),
    )
    notifier = WechatNotifier(webhook=WECHAT_HOOK)
    assert notifier.send_markdown_v2("hello", skip_risk_control=True) is False


def test_wechat_send_refuses_on_dns_failure(monkeypatch):
    """DNS failure at send time refuses the webhook."""
    dns = _DnsMap(
        {"qyapi.weixin.qq.com": socket.gaierror(socket.EAI_AGAIN, "temporary")}
    )
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("post after dns failure")),
    )
    notifier = WechatNotifier(webhook=WECHAT_HOOK)
    assert notifier.send_markdown_v2("hello", skip_risk_control=True) is False


def test_wechat_official_host_still_sends(monkeypatch):
    dns = _DnsMap({"qyapi.weixin.qq.com": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    posted = []
    finished = threading.Event()

    def fake_send(self, request, **kwargs):
        posted.append(request.url)
        finished.set()
        response = _ok()
        response.json = Mock(return_value={"errcode": 0})
        return response

    monkeypatch.setattr("video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", fake_send)
    notifier = WechatNotifier(webhook=WECHAT_HOOK)
    assert notifier.send_markdown_v2("hello", skip_risk_control=True) is True
    assert finished.wait(5)
    assert posted == [WECHAT_HOOK]


def test_feishu_and_lark_official_hosts_still_send(monkeypatch):
    dns = _DnsMap({"open.feishu.cn": ["1.2.3.4"], "open.larksuite.com": ["1.2.3.5"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    posted = []
    finished = threading.Event()

    def fake_send(self, request, **kwargs):
        posted.append(request.url)
        if len(posted) == 2:
            finished.set()
        response = _ok()
        response.json = Mock(return_value={"code": 0})
        return response

    monkeypatch.setattr("video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", fake_send)
    channel = FeishuChannel(webhook=FEISHU_HOOK)
    assert channel.send_text("hello", webhook=FEISHU_HOOK) is True
    assert channel.send_text("hello", webhook=LARK_HOOK) is True
    assert finished.wait(5)
    assert set(posted) == {FEISHU_HOOK, LARK_HOOK}


def test_feishu_refuses_non_official_host(monkeypatch):
    """A webhook host outside the official list is not posted."""
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted unofficial host")),
    )
    channel = FeishuChannel(webhook="https://evil.example/hook")
    assert channel.send_text("hello", webhook="https://evil.example/hook") is False


def test_transcribe_short_link_parse_leaves_event_loop_thread(bound_test_runtime):
    """Short-link expansion on /api/transcribe does not run on the loop thread."""
    seen = {}

    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        seen["offloaded"] = True
        seen["func"] = getattr(func, "__func__", func)
        seen["args"] = args
        return await real_to_thread(func, *args, **kwargs)

    def fake_parse(self, url, timeout=10):
        seen["url"] = url
        seen["parsed_thread"] = threading.get_ident()
        raise RuntimeError("stop after thread observation")

    from video_transcript_api.api.context import install_api_error_handlers
    from video_transcript_api.api.services.transcription import verify_token

    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(tasks_router)
    app.dependency_overrides[verify_token] = lambda: {"user_id": "u", "api_key": "k"}

    with patch(
        "video_transcript_api.api.routes.tasks.asyncio.to_thread", spy_to_thread
    ), patch(
        "video_transcript_api.utils.url_parser.URLParser.parse", fake_parse
    ):
        client = TestClient(app)
        client.post("/api/transcribe", json={"url": "https://b23.tv/abc"})

    assert seen.get("offloaded") is True
    assert seen.get("url") == "https://b23.tv/abc"


def test_redirect_preserves_cookies_and_drops_cross_host_credentials(monkeypatch):
    dns = _DnsMap({"a.example": ["1.2.3.4"], "b.example": ["1.2.3.5"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    seen = []

    def send(self, request, **kwargs):
        seen.append(dict(request.headers))
        if len(seen) == 1:
            response = _redirect("/next")
            headers = Message()
            headers.add_header("Set-Cookie", "session=value; Path=/")
            response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=headers))
            request.url = "https://1.2.3.4/start"
            return response
        if len(seen) == 2:
            return _redirect("https://b.example/next")
        return _ok()

    monkeypatch.setattr("video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", send)
    managed_request("GET", "https://a.example/start", headers={"Authorization": "secret"})
    assert seen[1].get("Cookie") == "session=value"
    assert "Authorization" not in seen[2]
    assert "Cookie" not in seen[2]


def test_no_redirect_and_rejection_redacts_webhook(monkeypatch, caplog):
    dns = _DnsMap({"qyapi.weixin.qq.com": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    monkeypatch.setattr("video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", lambda *a, **k: _redirect("https://example.com/"))
    response = managed_request("GET", WECHAT_HOOK, allow_redirects=False)
    assert response.status_code == 302
    with pytest.raises(_rejected()) as exc:
        managed_request("POST", "http://qyapi.weixin.qq.com/private?key=secret", official_webhook=True)
    assert "secret" not in str(exc.value)
    assert "private" not in str(exc.value)


def test_webhook_rechecks_dns_when_queue_sends(monkeypatch):
    policy = _policy()
    dns = _DnsMap({"qyapi.weixin.qq.com": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    policy.assert_official_webhook(WECHAT_HOOK)
    dns.mapping["qyapi.weixin.qq.com"] = [_PRIVATE_V6]
    sender = Mock(timeout=5, secret=None)
    with patch.object(policy.PinnedIPHTTPAdapter, "send") as send:
        with pytest.raises(_rejected()):
            policy.managed_webhook_send(sender, WECHAT_HOOK, {"msgtype": "text"})
    send.assert_not_called()


def test_redirect_307_keeps_body_and_pins_each_hop(monkeypatch):
    dns = _DnsMap({"a.example": ["1.2.3.4"], "b.example": ["1.2.3.5"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    seen = []
    def send(adapter, request, **kwargs):
        seen.append((adapter._pinned_ip, request.method, request.body, dict(request.headers)))
        return _redirect("https://b.example/next", 307) if len(seen) == 1 else _ok()
    monkeypatch.setattr("video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", send)
    managed_request("POST", "https://a.example/start", json={"text": "hello"}, headers={"Authorization": "secret"})
    assert [entry[0] for entry in seen] == ["1.2.3.4", "1.2.3.5"]
    assert seen[0][1:3] == seen[1][1:3]
    assert "Authorization" not in seen[1][3]


# ---------------------------------------------------------------------------
# Download write boundary (#443 #454): one shared place owns the response
# lifetime, the pre-write byte count and the absolute deadline measured from
# the start of the download.
# ---------------------------------------------------------------------------


class _StreamResponse:
    """Minimal streamed response stub: no sockets, fully deterministic."""

    def __init__(self, chunks, headers=None, stall_before_chunk=None, pause=0.0,
                 stall_pause=0.0):
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self.chunks = list(chunks)
        self.stall_before_chunk = stall_before_chunk
        self.pause = pause
        self.stall_pause = stall_pause
        self.closed = False
        self.status_code = 200

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        for index, chunk in enumerate(self.chunks):
            if self.stall_before_chunk is not None and index == self.stall_before_chunk:
                time.sleep(self.stall_pause)
                raise requests.exceptions.ReadTimeout("read timed out while waiting")
            if self.pause:
                time.sleep(self.pause)
            yield chunk

    def close(self):
        self.closed = True


def _install_stream(monkeypatch, response, captured=None):
    def fake_managed_request(method, url, **kwargs):
        if captured is not None:
            captured.update(kwargs)
        return response

    monkeypatch.setattr(_policy(), "managed_request", fake_managed_request)


def _warnings(monkeypatch):
    collected = []
    monkeypatch.setattr(
        _policy().logger, "warning", lambda message, *a, **k: collected.append(str(message))
    )
    return collected


def test_aborted_download_preserves_existing_destination(tmp_path, monkeypatch):
    policy = _policy()
    destination = tmp_path / "media"
    destination.write_bytes(b"original")
    response = _ok(b"oversized")
    monkeypatch.setattr(policy, "managed_request", lambda *a, **kw: response)
    with pytest.raises(policy.DownloadSizeLimitExceeded):
        policy.download_to_path("https://example.com/file", str(destination),
                                budget=policy.DownloadBudget(10), max_bytes=2)
    assert destination.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [destination]
    response.close.assert_called_once()


def test_download_streams_to_completion_and_closes_response(tmp_path, monkeypatch):
    budget = _policy().DownloadBudget()
    target = tmp_path / "audio.bin"
    response = _StreamResponse([b"aaaa", b"bbbb"])
    _install_stream(monkeypatch, response)
    warnings = _warnings(monkeypatch)

    outcome = _policy().download_to_path(
        "https://cdn.example/audio.bin", str(target), budget=budget, max_bytes=1024
    )

    assert outcome.written == 8
    assert outcome.expected is None
    assert Path(outcome.temporary_path).read_bytes() == b"aaaabbbb"
    assert not target.exists()
    assert response.closed is True
    assert warnings == []


def test_download_within_budget_matches_declared_length(tmp_path, monkeypatch):
    budget = _policy().DownloadBudget()
    target = tmp_path / "audio.bin"
    response = _StreamResponse([b"abcd", b"efgh"], {"Content-Length": "8"})
    _install_stream(monkeypatch, response)

    outcome = _policy().download_to_path(
        "https://cdn.example/audio.bin", str(target), budget=budget, max_bytes=1024
    )

    assert (outcome.written, outcome.expected) == (8, 8)
    assert Path(outcome.temporary_path).read_bytes() == b"abcdefgh"
    assert response.closed is True


def test_download_stalled_waiting_for_next_block_hits_absolute_deadline(
    tmp_path, monkeypatch
):
    budget = _policy().DownloadBudget(seconds=0.05)
    target = tmp_path / "audio.bin"
    # 第一块已经写完之后，连接在等待下一块时空转直到读超时触发
    response = _StreamResponse(
        [b"1234", b"5678"], stall_before_chunk=1, stall_pause=0.08
    )
    _install_stream(monkeypatch, response)
    warnings = _warnings(monkeypatch)

    with pytest.raises(_policy().DownloadDeadlineExceeded):
        _policy().download_to_path(
            "https://cdn.example/audio.bin", str(target), budget=budget, max_bytes=0
        )

    assert response.closed is True
    assert not target.exists()
    assert any("download-deadline-exceeded" in message for message in warnings)


def test_download_stops_when_slow_blocks_pass_the_absolute_deadline(
    tmp_path, monkeypatch
):
    budget = _policy().DownloadBudget(seconds=0.05)
    target = tmp_path / "audio.bin"
    response = _StreamResponse([b"1234", b"5678", b"90ab"], pause=0.03)
    _install_stream(monkeypatch, response)
    warnings = _warnings(monkeypatch)

    with pytest.raises(_policy().DownloadDeadlineExceeded):
        _policy().download_to_path(
            "https://cdn.example/audio.bin", str(target), budget=budget, max_bytes=0
        )

    assert response.closed is True
    assert not target.exists()
    assert any("download-deadline-exceeded" in message for message in warnings)


def test_stream_finishes_after_response_socket_is_closed(tmp_path, monkeypatch):
    response = _StreamResponse([b"complete"])
    response.raw = SimpleNamespace(_fp=SimpleNamespace(fp=None))
    _install_stream(monkeypatch, response)
    target = tmp_path / "audio.bin"
    outcome = _policy().download_to_path(
        "https://cdn.example/audio.bin", str(target), budget=_policy().DownloadBudget()
    )
    assert Path(outcome.temporary_path).read_bytes() == b"complete"
    assert response.closed is True
    assert not target.exists()


def test_worker_thread_can_start_the_next_download_after_a_deadline_abort(
    tmp_path, monkeypatch
):
    stalled_budget = _policy().DownloadBudget(seconds=0.05)
    stalled_response = _StreamResponse(
        [b"1234", b"5678"], stall_before_chunk=1, stall_pause=0.08
    )
    _install_stream(monkeypatch, stalled_response)
    with pytest.raises(_policy().DownloadDeadlineExceeded):
        _policy().download_to_path(
            "https://cdn.example/first.bin",
            str(tmp_path / "first.bin"),
            budget=stalled_budget,
            max_bytes=0,
        )

    next_response = _StreamResponse([b"next-file"], {"Content-Length": "9"})
    _install_stream(monkeypatch, next_response)
    outcome = _policy().download_to_path(
        "https://cdn.example/second.bin",
        str(tmp_path / "second.bin"),
        budget=_policy().DownloadBudget(),
        max_bytes=1024,
    )

    assert outcome.written == 9
    assert Path(outcome.temporary_path).read_bytes() == b"next-file"
    assert next_response.closed is True


def test_download_block_past_the_byte_limit_aborts_and_discards_partial_file(
    tmp_path, monkeypatch
):
    target = tmp_path / "audio.bin"
    response = _StreamResponse([b"12345", b"67890"])
    _install_stream(monkeypatch, response)
    warnings = _warnings(monkeypatch)

    with pytest.raises(_policy().DownloadSizeLimitExceeded):
        _policy().download_to_path(
            "https://cdn.example/audio.bin",
            str(target),
            budget=_policy().DownloadBudget(),
            max_bytes=8,
        )

    assert response.closed is True
    assert not target.exists()
    assert any("download-size-limit-exceeded" in message for message in warnings)


def test_download_declared_length_over_the_limit_aborts_before_writing(
    tmp_path, monkeypatch
):
    target = tmp_path / "audio.bin"
    response = _StreamResponse([b"never-written"], {"Content-Length": "4096"})
    _install_stream(monkeypatch, response)
    warnings = _warnings(monkeypatch)

    with pytest.raises(_policy().DownloadSizeLimitExceeded):
        _policy().download_to_path(
            "https://cdn.example/audio.bin",
            str(target),
            budget=_policy().DownloadBudget(),
            max_bytes=16,
        )

    assert response.closed is True
    assert not target.exists()
    assert any("download-size-limit-exceeded" in message for message in warnings)


def test_zero_byte_limit_writes_the_whole_unknown_length_body(tmp_path, monkeypatch):
    target = tmp_path / "audio.bin"
    body = [b"x" * 4096] * 4
    response = _StreamResponse(body)
    _install_stream(monkeypatch, response)

    outcome = _policy().download_to_path(
        "https://cdn.example/audio.bin",
        str(target),
        budget=_policy().DownloadBudget(),
        max_bytes=0,
    )

    assert outcome.written == 4 * 4096
    assert Path(outcome.temporary_path).stat().st_size == 4 * 4096


def test_download_request_timeout_is_capped_by_the_remaining_budget(tmp_path, monkeypatch):
    captured = {}
    response = _StreamResponse([b"data"], {"Content-Length": "4"})
    _install_stream(monkeypatch, response, captured)
    policy = _policy()
    budget = policy.DownloadBudget(seconds=policy.DOWNLOAD_READ_TIMEOUT_SECONDS + 5)

    policy.download_to_path(
        "https://cdn.example/audio.bin", str(tmp_path / "a.bin"), budget=budget, max_bytes=0
    )

    connect_timeout, read_timeout = captured["timeout"]
    assert connect_timeout <= policy.DOWNLOAD_CONNECT_TIMEOUT_SECONDS
    assert read_timeout <= budget.seconds
    assert captured["stream"] is True


def test_written_byte_check_passes_at_the_limit_and_rejects_one_byte_over():
    policy = _policy()
    limit = 1024

    policy.check_written_bytes("boundary", limit, limit)
    with pytest.raises(policy.DownloadSizeLimitExceeded):
        policy.check_written_bytes("boundary", limit + 1, limit)
    # 0 表示不限：任何写入量都放行
    policy.check_written_bytes("boundary", limit * 1024, 0)


def test_caller_cookies_do_not_cross_origin(monkeypatch):
    dns = _DnsMap({"a.example": ["1.2.3.4"], "b.example": ["1.2.3.5"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    seen = []
    def send(adapter, request, **kwargs):
        seen.append(dict(request.headers))
        return _redirect("https://b.example/next") if len(seen) == 1 else _ok()
    monkeypatch.setattr(_policy().PinnedIPHTTPAdapter, "send", send)
    managed_request("GET", "https://a.example/start", cookies={"secret": "value"})
    assert seen[0]["Cookie"] == "secret=value"
    assert "Cookie" not in seen[1]


def test_proxy_scheme_rejected_and_idna_hostname_pinned(monkeypatch):
    dns = _DnsMap({"xn--bcher-kva.example": ["1.2.3.4"]})
    monkeypatch.setattr(socket, "getaddrinfo", dns.getaddrinfo)
    seen = []
    def send(adapter, request, **kwargs):
        seen.append((adapter._hostname, request.url))
        return _ok()
    monkeypatch.setattr(_policy().PinnedIPHTTPAdapter, "send", send)
    with pytest.raises(_rejected(), match="proxy scheme"):
        managed_request("GET", "https://bücher.example/a", proxies={"https": "socks5h://proxy.example:1080"})
    assert not seen
    managed_request("GET", "https://bücher.example/a", proxies={"https": "http://proxy.example:8080"})
    assert seen == [("xn--bcher-kva.example", "https://xn--bcher-kva.example/a")]
