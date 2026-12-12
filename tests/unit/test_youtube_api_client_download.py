"""YouTube API 客户端落盘边界的回归测试 (#454)。

客户端下载音频时同样受 storage.max_download_size_mb 约束：阈值两侧、长度
未知、阈值为 0（不限）四种情况的行为必须与其他下载路径一致——超限立即中止、
部分文件删除，写入量不会超过阈值一个块以上。

Console output English only, no emoji.
"""

import os
import socket
import time

import pytest
import requests

from video_transcript_api.downloaders.youtube_api_client import YouTubeApiClient
from video_transcript_api.utils.outbound_request_policy import (
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadSizeLimitExceeded,
    OutboundRequestRejected,
    managed_request,
)

MANAGED_REQUEST_PATH = "video_transcript_api.utils.outbound_request_policy.managed_request"


class _StreamResponse:
    def __init__(self, chunks, headers=None):
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self.chunks = list(chunks)
        self.closed = False
        self.status_code = 200
        self.raw = None
        self.is_redirect = False
        self.cookies = requests.cookies.RequestsCookieJar()

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


def _client():
    return YouTubeApiClient(
        {"base_url": "https://api.example", "api_key": "test-key", "timeout": 5}
    )


def _serve(monkeypatch, response):
    def fake_managed_request(method, url, **kwargs):
        return response

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_managed_request)


def _collect_size_limit_logs(monkeypatch):
    collected = []
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.logger.warning",
        lambda message, *args, **kwargs: collected.append(str(message)),
    )
    return collected


def test_download_at_the_byte_limit_is_written(tmp_path, monkeypatch):
    payload = b"12345678"
    response = _StreamResponse([payload], {"Content-Length": str(len(payload))})
    _serve(monkeypatch, response)

    local_path = _client().download_to_local(
        "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=8
    )

    assert local_path == str(tmp_path / "audio.m4a")
    with open(local_path, "rb") as downloaded_file:
        assert downloaded_file.read() == payload
    assert response.closed is True


def test_download_one_byte_over_the_limit_is_aborted(tmp_path, monkeypatch):
    payload = b"123456789"
    response = _StreamResponse([payload])
    _serve(monkeypatch, response)
    logs = _collect_size_limit_logs(monkeypatch)

    with pytest.raises(DownloadSizeLimitExceeded):
        _client().download_to_local(
            "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=8
        )

    assert response.closed is True
    assert not (tmp_path / "audio.m4a").exists()
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_download_unknown_length_over_the_limit_is_aborted(tmp_path, monkeypatch):
    response = _StreamResponse([b"unknown-length-body"])
    _serve(monkeypatch, response)
    logs = _collect_size_limit_logs(monkeypatch)

    with pytest.raises(DownloadSizeLimitExceeded):
        _client().download_to_local(
            "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=8
        )

    assert not (tmp_path / "audio.m4a").exists()
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_download_zero_limit_is_unlimited(tmp_path, monkeypatch):
    payload = b"z" * 4096
    response = _StreamResponse([payload], {"Content-Length": str(len(payload))})
    _serve(monkeypatch, response)

    local_path = _client().download_to_local(
        "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=0
    )

    assert os.path.getsize(local_path) == len(payload)


def test_download_without_explicit_limit_reads_storage_config(tmp_path, monkeypatch):
    """未显式传上限时取与 HTTP 落盘路径同一个 storage 配置读取点。"""
    payload = b"q" * 4096
    response = _StreamResponse([payload], {"Content-Length": str(len(payload))})
    _serve(monkeypatch, response)
    monkeypatch.setattr(
        "video_transcript_api.downloaders.youtube_api_client.load_config",
        lambda: {"storage": {"max_download_size_mb": 1}},
    )
    seen = {}
    monkeypatch.setattr(
        "video_transcript_api.downloaders.youtube_api_client.max_download_bytes_from_config",
        lambda config: seen.update(config=config) or 8,
    )
    logs = _collect_size_limit_logs(monkeypatch)

    with pytest.raises(DownloadSizeLimitExceeded):
        _client().download_to_local("/api/v1/files/audio.m4a", target_dir=str(tmp_path))

    assert seen["config"] == {"storage": {"max_download_size_mb": 1}}
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_download_stalled_stream_is_cut_by_the_absolute_deadline(tmp_path, monkeypatch):
    """客户端落盘同样受从下载开始算起的绝对截止约束。"""

    class _StalledResponse(_StreamResponse):
        def iter_content(self, chunk_size):
            time.sleep(0.08)
            raise requests.exceptions.ReadTimeout("read timed out while waiting")

    response = _StalledResponse([])
    _serve(monkeypatch, response)
    monkeypatch.setattr(
        "video_transcript_api.downloaders.youtube_api_client.DownloadBudget",
        lambda: DownloadBudget(seconds=0.05),
    )

    with pytest.raises(DownloadDeadlineExceeded):
        _client().download_to_local(
            "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=0
        )

    assert response.closed is True
    assert not (tmp_path / "audio.m4a").exists()


def test_configured_private_endpoint_same_origin_can_download(tmp_path, monkeypatch):
    """The exact configured service origin is trusted without disabling bounds."""
    payload = b"12345678"
    response = _StreamResponse([payload])
    sent_to = []

    def fake_send(adapter, request, **kwargs):
        sent_to.append(adapter._pinned_ip)
        return response

    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        fake_send,
    )
    client = YouTubeApiClient(
        {
            "base_url": "http://[fd00::8]:8000",
            "api_key": "test-key",
            "timeout": 5,
        }
    )

    local_path = client.download_to_local(
        "/api/v1/files/audio.m4a", target_dir=str(tmp_path), max_bytes=8
    )

    assert sent_to == ["fd00::8"]
    with open(local_path, "rb") as downloaded_file:
        assert downloaded_file.read() == payload
    assert response.closed is True


def test_other_private_origin_remains_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("a different private origin was requested")
        ),
    )
    client = YouTubeApiClient(
        {
            "base_url": "http://[fd00::8]:8000",
            "api_key": "test-key",
            "timeout": 5,
        }
    )

    with pytest.raises(OutboundRequestRejected):
        client.download_to_local(
            "http://[fd00::9]:8000/api/v1/files/audio.m4a",
            target_dir=str(tmp_path),
            max_bytes=8,
        )

    assert not (tmp_path / "audio.m4a").exists()


@pytest.mark.parametrize(
    "failure_type",
    [requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout],
)
def test_single_address_failure_is_not_retried_on_another_address(
    monkeypatch, failure_type
):
    """One prepared request is sent once; the original transport error escapes."""
    sent_to = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        assert host == "api.example"
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.5", port)),
        ]

    def fake_send(adapter, request, **kwargs):
        sent_to.append(adapter._pinned_ip)
        raise failure_type("transport failed")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        fake_send,
    )

    with pytest.raises(failure_type):
        managed_request("GET", "https://api.example/audio.m4a", timeout=(1, 1))

    assert sent_to == ["1.2.3.4"]
