"""Download integrity regressions using streamed fake HTTP responses."""

import gzip
import os
import socket

import pytest
import requests

from video_transcript_api.downloaders.base import BaseDownloader
from video_transcript_api.downloaders.generic import GenericDownloader
from video_transcript_api.utils import outbound_request_policy
from video_transcript_api.utils.outbound_request_policy import (
    DEFAULT_MEDIA_USER_AGENT,
    managed_request,
)

# 落盘请求统一从受管出站入口发出；测试只在这一个接缝上打桩。
MANAGED_REQUEST_PATH = "video_transcript_api.utils.outbound_request_policy.managed_request"


class _FakeResponse:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self.status_code = 200

    def raise_for_status(self):
        return None

    def close(self):
        return None

    def iter_content(self, chunk_size):
        yield self.body


class _GenericTempManager:
    def __init__(self, task_dir):
        self.task_dir = task_dir

    def get_current_task_dir(self):
        return self.task_dir


class _BaseTempManager:
    def __init__(self, temp_dir):
        self.temp_dir = temp_dir
        self.created = []

    def create_temp_file(self, suffix):
        path = os.path.join(self.temp_dir, f"download{suffix}")
        self.created.append(path)
        return path

    def untrack_file(self, path):
        return None


class _ConcreteBaseDownloader(BaseDownloader):
    def can_handle(self, url):
        return True

    def extract_video_id(self, url):
        return "test"

    def _fetch_metadata(self, url, video_id):
        raise NotImplementedError

    def _fetch_download_info(self, url, video_id):
        raise NotImplementedError

    def get_subtitle(self, url):
        return None


def _make_generic(tmp_path):
    downloader = GenericDownloader()
    task_dir = tmp_path / "task"
    task_dir.mkdir(exist_ok=True)
    downloader.temp_manager = _GenericTempManager(str(task_dir))
    downloader.max_download_bytes = 0
    return downloader, task_dir


def test_existing_partial_file_is_replaced_by_full_200_body(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    local_path = task_dir / "audio.mp3"
    local_path.write_bytes(b"old-partial")
    payload = b"complete-server-response"
    response = _FakeResponse(payload, {"content-length": str(len(payload))})
    requests_seen = []

    def fake_request(method, url, **kwargs):
        requests_seen.append((method, kwargs))
        return response

    # generic 的落盘循环已并入受管出站入口，断言点随之落在这里
    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(local_path)
    assert local_path.read_bytes() == payload
    assert all("Range" not in (kwargs.get("headers") or {}) for _, kwargs in requests_seen)


def test_generic_empty_response_without_content_length_fails_and_leaves_no_file(
    tmp_path, monkeypatch
):
    downloader, task_dir = _make_generic(tmp_path)
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *args, **kwargs: _FakeResponse(b""))
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result is None
    assert not (task_dir / "audio.mp3").exists()


def test_generic_nonempty_body_without_content_length_runs_media_validation(
    tmp_path, monkeypatch
):
    downloader, task_dir = _make_generic(tmp_path)
    payload = b"media-payload"
    validations = []
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH,
        lambda *args, **kwargs: _FakeResponse(payload),
    )
    monkeypatch.setattr(
        downloader,
        "_validate_media_file",
        lambda path: validations.append(path) or True,
    )

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(task_dir / "audio.mp3")
    assert (task_dir / "audio.mp3").read_bytes() == payload
    assert len(validations) == 1
    assert os.path.dirname(validations[0]) == str(task_dir)
    assert validations[0] != str(task_dir / "audio.mp3")


def test_generic_streaming_size_limit_discards_oversized_body(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    downloader.max_download_bytes = 3
    payload = b"too-large"
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH,
        lambda *args, **kwargs: _FakeResponse(payload),
    )

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result is None
    assert not (task_dir / "audio.mp3").exists()


def test_base_content_length_mismatch_fails_and_discards_temp_file(
    tmp_path, monkeypatch
):
    downloader = _ConcreteBaseDownloader()
    downloader.temp_manager = _BaseTempManager(str(tmp_path))
    downloader.max_download_bytes = 0
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH,
        lambda *args, **kwargs: _FakeResponse(
            b"short", {"Content-Length": "12", "Content-Encoding": "IdEnTiTy"}
        ),
    )
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    error_logs = []
    monkeypatch.setattr(
        "video_transcript_api.downloaders.base.logger.error",
        lambda message, *args, **kwargs: error_logs.append(message),
    )

    result = downloader.download_file(
        "https://files.example/audio.mp4", "audio.mp4", max_retries=1
    )

    assert result is None
    assert downloader.temp_manager.created
    assert not os.path.exists(downloader.temp_manager.created[0])
    assert any("DOWNLOAD_LENGTH_MISMATCH" in str(message) for message in error_logs)


def test_base_gzip_length_is_not_compared_to_decoded_bytes(tmp_path, monkeypatch):
    downloader = _ConcreteBaseDownloader()
    downloader.temp_manager = _BaseTempManager(str(tmp_path))
    downloader.max_download_bytes = 0
    decoded_body = b"decoded-payload-" * 128
    compressed_body = gzip.compress(decoded_body)
    assert len(compressed_body) < len(decoded_body)
    response = _FakeResponse(
        decoded_body,
        {
            "Content-Encoding": "gzip",
            "Content-Length": str(len(compressed_body)),
        },
    )
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH,
        lambda *args, **kwargs: response,
    )
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)

    result = downloader.download_file(
        "https://files.example/audio.mp4", "audio.mp4", max_retries=1
    )

    assert result == downloader.temp_manager.created[0]
    with open(result, "rb") as downloaded_file:
        assert downloaded_file.read() == decoded_body


def test_generic_gzip_length_is_not_compared_to_decoded_bytes(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    decoded_body = b"decoded-payload-" * 128
    compressed_body = gzip.compress(decoded_body)
    assert len(compressed_body) < len(decoded_body)
    response = _FakeResponse(
        decoded_body,
        {
            "Content-Encoding": "gzip",
            "Content-Length": str(len(compressed_body)),
        },
    )
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *args, **kwargs: response)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(task_dir / "audio.mp3")
    assert (task_dir / "audio.mp3").read_bytes() == decoded_body


# ---------------------------------------------------------------------------
# Byte limit (#454): the same threshold behaviour on both HTTP downloaders --
# threshold both sides, unknown length, and 0 meaning unlimited.
# ---------------------------------------------------------------------------


def _collect_size_limit_logs(monkeypatch):
    collected = []
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.logger.warning",
        lambda message, *args, **kwargs: collected.append(str(message)),
    )
    return collected


def _make_base(tmp_path):
    downloader = _ConcreteBaseDownloader()
    downloader.temp_manager = _BaseTempManager(str(tmp_path))
    return downloader


def _collect_warnings(monkeypatch, logger_path):
    collected = []
    monkeypatch.setattr(
        logger_path, lambda message, *args, **kwargs: collected.append(str(message))
    )
    return collected


def _make_generic_with_limit(tmp_path, limit):
    downloader, task_dir = _make_generic(tmp_path)
    downloader.max_download_bytes = limit
    return downloader, task_dir


def test_base_body_one_byte_over_the_byte_limit_is_aborted(tmp_path, monkeypatch):
    downloader = _make_base(tmp_path)
    downloader.max_download_bytes = 8
    response = _FakeResponse(b"123456789", {"Content-Length": "9"})
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *args, **kwargs: response)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    logs = _collect_size_limit_logs(monkeypatch)

    result = downloader.download_file(
        "https://files.example/audio.mp4", "audio.mp4", max_retries=1
    )

    assert result is None
    assert not os.path.exists(downloader.temp_manager.created[0])
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_base_unknown_length_body_over_the_limit_is_aborted(tmp_path, monkeypatch):
    downloader = _make_base(tmp_path)
    downloader.max_download_bytes = 8
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH, lambda *args, **kwargs: _FakeResponse(b"unknown-length-body")
    )
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    logs = _collect_size_limit_logs(monkeypatch)

    result = downloader.download_file(
        "https://files.example/audio.mp4", "audio.mp4", max_retries=1
    )

    assert result is None
    assert not os.path.exists(downloader.temp_manager.created[0])
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_generic_body_exactly_at_the_byte_limit_is_accepted(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic_with_limit(tmp_path, 8)
    response = _FakeResponse(b"12345678", {"content-length": "8"})
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *args, **kwargs: response)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    logs = _collect_size_limit_logs(monkeypatch)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(task_dir / "audio.mp3")
    assert (task_dir / "audio.mp3").read_bytes() == b"12345678"
    assert not any("download-size-limit-exceeded" in message for message in logs)


def test_generic_body_one_byte_over_the_byte_limit_is_aborted(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic_with_limit(tmp_path, 8)
    response = _FakeResponse(b"123456789")
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *args, **kwargs: response)
    logs = _collect_size_limit_logs(monkeypatch)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result is None
    assert not (task_dir / "audio.mp3").exists()
    assert any("download-size-limit-exceeded" in message for message in logs)


def test_generic_zero_limit_accepts_any_body_size(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic_with_limit(tmp_path, 0)
    payload = b"y" * 4096
    monkeypatch.setattr(
        MANAGED_REQUEST_PATH,
        lambda *args, **kwargs: _FakeResponse(payload, {"content-length": str(len(payload))}),
    )
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(task_dir / "audio.mp3")
    assert (task_dir / "audio.mp3").read_bytes() == payload


def test_existing_destination_survives_download_failures(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    destination = task_dir / "audio.mp3"
    destination.write_bytes(b"original")
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: False)
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *a, **k: _FakeResponse(b"bad"))
    assert downloader.download_file("https://files.example/audio.mp3", "audio.mp3") is None
    assert destination.read_bytes() == b"original"
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *a, **k: _FakeResponse(b"bad", {"content-length": "4"}))
    assert downloader.download_file("https://files.example/audio.mp3", "audio.mp3") is None
    assert destination.read_bytes() == b"original"
    downloader.max_download_bytes = 1
    monkeypatch.setattr(MANAGED_REQUEST_PATH, lambda *a, **k: _FakeResponse(b"bad"))
    assert downloader.download_file("https://files.example/audio.mp3", "audio.mp3") is None
    assert destination.read_bytes() == b"original"
    assert list(task_dir.iterdir()) == [destination]


def test_generic_forwards_download_credentials(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    downloader.download_headers = {"Authorization": "Bearer test", "Cookie": "session=test"}
    seen = {}
    def fake_request(method, url, **kwargs):
        seen.update(kwargs)
        return _FakeResponse(b"media")
    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    assert downloader.download_file("https://files.example/audio.mp3", "audio.mp3") == str(task_dir / "audio.mp3")
    expected = dict(downloader.download_headers)
    expected["User-Agent"] = DEFAULT_MEDIA_USER_AGENT
    assert seen["headers"] == expected


def test_read_failure_is_retried_within_budget_and_preserves_destination(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    destination = task_dir / "audio.mp3"
    destination.write_bytes(b"original")
    sent = []

    class FailedResponse(_FakeResponse):
        def iter_content(self, chunk_size):
            yield b"partial"
            raise requests.exceptions.ConnectionError("read failed")

    def send(method, url, **kwargs):
        sent.append(method)
        if len(sent) == 1:
            return FailedResponse(b"")
        return _FakeResponse(b"complete", {"content-length": "8"})

    monkeypatch.setattr(MANAGED_REQUEST_PATH, send)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    warnings = _collect_warnings(
        monkeypatch, "video_transcript_api.downloaders.generic.logger.warning"
    )

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(destination)
    assert sent == ["GET", "GET"]
    assert destination.read_bytes() == b"complete"
    assert list(task_dir.iterdir()) == [destination]
    retry_logs = [message for message in warnings if "download-read-retry" in message]
    assert len(retry_logs) == 1
    assert "attempt=1/3" in retry_logs[0]
    assert "ConnectionError" in retry_logs[0]
    assert "read failed" in retry_logs[0]
    assert "remaining_budget=" in retry_logs[0]


# ---------------------------------------------------------------------------
# Default media browser UA at the single download boundary (#601)
# ---------------------------------------------------------------------------


def test_download_to_path_injects_default_media_user_agent(tmp_path, monkeypatch):
    captured = {}

    def fake_request(method, url, **kwargs):
        captured.update(kwargs)
        return _FakeResponse(b"payload")

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    outcome = outbound_request_policy.download_to_path(
        "https://cdn.example/audio.mp3",
        str(tmp_path / "audio.mp3"),
        budget=outbound_request_policy.DownloadBudget(),
        max_bytes=0,
    )

    headers = requests.structures.CaseInsensitiveDict(captured["headers"])
    assert headers["User-Agent"] == DEFAULT_MEDIA_USER_AGENT
    with open(outcome.temporary_path, "rb") as handle:
        assert handle.read() == b"payload"


@pytest.mark.parametrize("header_name", ["User-Agent", "user-agent"])
def test_download_to_path_preserves_explicit_user_agent(
    tmp_path, monkeypatch, header_name
):
    captured = {}

    def fake_request(method, url, **kwargs):
        captured.update(kwargs)
        return _FakeResponse(b"payload")

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    outbound_request_policy.download_to_path(
        "https://cdn.example/audio.mp3",
        str(tmp_path / "audio.mp3"),
        budget=outbound_request_policy.DownloadBudget(),
        max_bytes=0,
        headers={header_name: "CustomMediaUA/1.0"},
    )

    headers = captured["headers"]
    ua_keys = [key for key in headers if key.lower() == "user-agent"]
    assert len(ua_keys) == 1
    assert headers[ua_keys[0]] == "CustomMediaUA/1.0"
    assert DEFAULT_MEDIA_USER_AGENT not in headers.values()


def test_managed_request_does_not_inject_browser_user_agent(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    seen_headers = []

    def fake_send(adapter, request, **kwargs):
        seen_headers.append(dict(request.headers))
        response = requests.Response()
        response.status_code = 200
        response.headers = requests.structures.CaseInsensitiveDict({})
        response._content = b""
        return response

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send",
        fake_send,
    )
    managed_request("GET", "https://media.example/audio.mp3", timeout=5)

    assert len(seen_headers) == 1
    assert seen_headers[0].get("User-Agent") == requests.utils.default_user_agent()
    assert seen_headers[0].get("User-Agent") != DEFAULT_MEDIA_USER_AGENT


def test_generic_head_probe_carries_default_media_user_agent(tmp_path, monkeypatch):
    downloader, _task_dir = _make_generic(tmp_path)
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(
            (method, requests.structures.CaseInsensitiveDict(kwargs.get("headers")))
        )
        return _FakeResponse(b"", {"Content-Type": "audio/mpeg"})

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(
        "video_transcript_api.downloaders.generic.managed_request", fake_request
    )
    monkeypatch.setattr(
        "video_transcript_api.utils.url_validator.socket.getaddrinfo", fake_getaddrinfo
    )
    info = downloader.get_video_info("https://files.example/audio-without-extension")

    assert info["is_generic"] is True
    head_calls = [headers for method, headers in calls if method.lower() == "head"]
    assert len(head_calls) == 2
    assert all(
        headers["User-Agent"] == DEFAULT_MEDIA_USER_AGENT for headers in head_calls
    )


class _HttpErrorResponse(_FakeResponse):
    def __init__(self, status_code):
        super().__init__(b"", {"content-length": "0"})
        self.status_code = status_code

    def raise_for_status(self):
        raise requests.exceptions.HTTPError(
            f"{self.status_code} Client Error", response=self
        )


@pytest.mark.parametrize("status_code", [403, 404, 410])
def test_generic_permanent_http_status_fails_without_retry(
    tmp_path, monkeypatch, status_code
):
    downloader, task_dir = _make_generic(tmp_path)
    destination = task_dir / "audio.mp3"
    destination.write_bytes(b"original")
    calls = []
    sleeps = []

    def fake_request(method, url, **kwargs):
        calls.append(method)
        return _HttpErrorResponse(status_code)

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result is None
    assert calls == ["GET"]
    assert sleeps == []
    assert destination.read_bytes() == b"original"
    assert list(task_dir.iterdir()) == [destination]


def test_generic_read_timeout_is_retried_within_budget(tmp_path, monkeypatch):
    downloader, task_dir = _make_generic(tmp_path)
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(method)
        if len(calls) == 1:
            raise requests.exceptions.ReadTimeout("read timed out")
        return _FakeResponse(b"complete", {"content-length": "8"})

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    warnings = _collect_warnings(
        monkeypatch, "video_transcript_api.downloaders.generic.logger.warning"
    )

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result == str(task_dir / "audio.mp3")
    assert (task_dir / "audio.mp3").read_bytes() == b"complete"
    assert calls == ["GET", "GET"]
    retry_logs = [m for m in warnings if "download-read-retry" in m]
    assert len(retry_logs) == 1
    assert "ReadTimeout" in retry_logs[0]
    assert "read timed out" in retry_logs[0]


def test_generic_read_failure_exhausts_retries_without_touching_destination(
    tmp_path, monkeypatch
):
    downloader, task_dir = _make_generic(tmp_path)
    destination = task_dir / "audio.mp3"
    destination.write_bytes(b"original")
    calls = []

    class FailedResponse(_FakeResponse):
        def iter_content(self, chunk_size):
            yield b"partial"
            raise requests.exceptions.ConnectionError("read failed")

    def fake_request(method, url, **kwargs):
        calls.append(method)
        return FailedResponse(b"")

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    warnings = _collect_warnings(
        monkeypatch, "video_transcript_api.downloaders.generic.logger.warning"
    )

    result = downloader.download_file("https://files.example/audio.mp3", "audio.mp3")

    assert result is None
    assert len(calls) == 3
    assert destination.read_bytes() == b"original"
    assert list(task_dir.iterdir()) == [destination]
    assert len([m for m in warnings if "download-read-retry" in m]) == 3


@pytest.mark.parametrize(
    ("failure", "expected_error", "expected_reason"),
    [
        ("mid_stream", "ConnectionError", "connection reset mid-stream"),
        ("timeout", "ReadTimeout", "read timed out"),
    ],
)
def test_base_read_failure_retries_within_budget_and_publishes(
    tmp_path, monkeypatch, failure, expected_error, expected_reason
):
    downloader = _make_base(tmp_path)
    sent = []

    class FailedResponse(_FakeResponse):
        def iter_content(self, chunk_size):
            yield b"partial"
            raise requests.exceptions.ConnectionError("connection reset mid-stream")

    def fake_request(method, url, **kwargs):
        sent.append(method)
        if len(sent) > 1:
            return _FakeResponse(b"complete")
        if failure == "timeout":
            raise requests.exceptions.ReadTimeout("read timed out")
        return FailedResponse(b"")

    monkeypatch.setattr(MANAGED_REQUEST_PATH, fake_request)
    monkeypatch.setattr(downloader, "_validate_media_file", lambda path: True)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    warnings = _collect_warnings(
        monkeypatch, "video_transcript_api.downloaders.base.logger.warning"
    )

    result = downloader.download_file(
        "https://files.example/audio.mp4", "audio.mp4", max_retries=2
    )

    assert result == downloader.temp_manager.created[0]
    with open(result, "rb") as handle:
        assert handle.read() == b"complete"
    assert sent == ["GET", "GET"]
    assert sorted(os.listdir(tmp_path)) == ["download.mp4"]
    retry_logs = [m for m in warnings if "download-read-retry" in m]
    assert len(retry_logs) == 1
    assert "attempt=1/2" in retry_logs[0]
    assert expected_error in retry_logs[0]
    assert expected_reason in retry_logs[0]
    assert "remaining_budget=" in retry_logs[0]
