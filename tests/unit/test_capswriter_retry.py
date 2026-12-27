#!/usr/bin/env python
# coding: utf-8

"""
CapsWriter 客户端重试逻辑测试

覆盖官方 SDK 的可重试错误、不可重试错误和确定性失败结果。

#453: ``capswriter.max_retries`` is the total attempt cap. Two paths are pinned
against the locked SDK itself (``capswriter_asr.client``): a real transport
connection error (the SDK reports ``connection_lost`` with ``retryable=False``,
so a single attempt) and a server ``retryable`` error frame (which the SDK
passes through, so the cap is reached). The shipped example config must
describe exactly this behaviour.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
# The locked SDK references ``websockets.exceptions`` when it wraps a transport
# error. A real ``connect()`` imports that submodule; the transport double below
# must not change the module state a real attempt leaves behind.
import websockets.exceptions  # noqa: F401
from capswriter_asr import AsrError, Transcript
from capswriter_asr import client as sdk_client

from video_transcript_api.transcriber.capswriter_client import CapsWriterClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("option", ["--server", "--port"])
def test_legacy_cli_options_provide_migration_message(monkeypatch, capsys, option):
    import sys
    from video_transcript_api.transcriber import capswriter_client

    monkeypatch.setattr(capswriter_client.Config, "load_from_project_config", lambda: None)
    monkeypatch.setattr(capswriter_client, "load_config", lambda: {})
    monkeypatch.setattr(sys, "argv", ["capswriter", "audio.wav", option, "1234"])
    assert capswriter_client.main() != 0
    assert "migrate to --server-url" in capsys.readouterr().out


async def _healthy_health_check(url):
    return 200, json.dumps({"protocol_version": 2, "encodings": ["flac"]}).encode("utf-8")


def _make_client(max_retries=3, retry_delay=0):
    """Build a client without loading project configuration."""
    with patch.object(CapsWriterClient, "__init__", lambda self: None):
        client = CapsWriterClient()
    client.max_retries = max_retries
    client.retry_delay = retry_delay
    client.log = MagicMock()
    return client


def _successful_transcript():
    return Transcript(
        text="hello",
        tokens=["hello"],
        timestamps=[0.0],
        duration=1.0,
        raw={"task_id": "task-1", "text_accu": "hello", "tokens": ["hello"], "timestamps": [0.0]},
    )


def test_retryable_asr_error_reaches_max_retries():
    client = _make_client(max_retries=3, retry_delay=7)
    error = AsrError("overloaded", "try again", retryable=True)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        side_effect=error,
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.random.uniform",
        side_effect=lambda low, high: low + (high - low) * 0.4,
    ), patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (False, [])
    assert sdk_call.call_count == 3
    delays = [entry.args[0] for entry in sleep.call_args_list]
    assert delays == [pytest.approx(5.95), pytest.approx(11.9)]
    retry_logs = [
        entry.args[0]
        for entry in client.log.call_args_list
        if entry.args and "秒后重试" in entry.args[0]
    ]
    assert retry_logs == ["等待 5.95 秒后重试...", "等待 11.90 秒后重试..."]


def test_sdk_default_timeout_asr_error_with_retryable_false_is_not_retried():
    """Lock SDK default behavior: AsrError('timeout', retryable=False) does not retry.

    This does not assert overriding an explicit retryable=True error frame; the
    client follows exc.retryable directly.
    """
    client = _make_client(max_retries=5, retry_delay=7)
    error = AsrError("timeout", "idle timeout exceeded", retryable=False)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        side_effect=error,
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (False, [])
    assert sdk_call.call_count == 1
    sleep.assert_not_called()
    assert client.last_failure_detail.startswith("code=timeout")


def test_retryable_asr_error_backoff_is_capped_at_60s_with_jitter():
    """Keep 25% downward jitter active even when exponential delay hits the 60s cap."""
    error = AsrError("overloaded", "busy", retryable=True)

    for sample, expected in (
        (lambda low, _high: low, [7.5, 15.0, 30.0, 45.0, 45.0]),
        (lambda _low, high: high, [10.0, 20.0, 40.0, 60.0, 60.0]),
    ):
        client = _make_client(max_retries=6, retry_delay=10)
        with patch(
            "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
            side_effect=error,
        ) as sdk_call, patch(
            "video_transcript_api.transcriber.capswriter_client.random.uniform",
            side_effect=sample,
        ), patch(
            "video_transcript_api.transcriber.capswriter_client.time.sleep"
        ) as sleep:
            success, files = client.transcribe_file("audio.mp4", output_base="audio")

        assert (success, files) == (False, [])
        assert sdk_call.call_count == 6
        delays = [entry.args[0] for entry in sleep.call_args_list]
        assert delays == [pytest.approx(value) for value in expected]


def test_non_retryable_asr_error_calls_sdk_once_and_logs_code():
    client = _make_client(max_retries=5, retry_delay=7)
    error = AsrError("bad_request", "invalid request", retryable=False)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        side_effect=error,
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (False, [])
    assert sdk_call.call_count == 1
    sleep.assert_not_called()
    failure_logs = [
        entry.args[0]
        for entry in client.log.call_args_list
        if entry.args and "转录文件失败" in entry.args[0]
    ]
    assert failure_logs == [
        "转录文件失败: audio.mp4, code=bad_request, 原因: invalid request"
    ]


def test_non_asr_error_calls_sdk_once():
    client = _make_client(max_retries=5, retry_delay=7)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        side_effect=RuntimeError("unexpected failure"),
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (False, [])
    assert sdk_call.call_count == 1
    sleep.assert_not_called()


def test_success_returns_immediately_after_saving_results():
    client = _make_client(max_retries=3)
    client._save_results = AsyncMock(return_value=[Path("result.txt")])

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        return_value=_successful_transcript(),
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (True, [Path("result.txt")])
    assert sdk_call.call_count == 1
    sleep.assert_not_called()


def test_missing_output_is_deterministic_failure_without_retry():
    client = _make_client(max_retries=5, retry_delay=7)
    client._save_results = AsyncMock(return_value=[])

    with patch(
        "video_transcript_api.transcriber.capswriter_client.transcribe_file_sync",
        return_value=_successful_transcript(),
    ) as sdk_call, patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file("audio.mp4", output_base="audio")

    assert (success, files) == (False, [])
    assert sdk_call.call_count == 1
    sleep.assert_not_called()


class _ScriptedSDKWebSocket:
    """Server side of one locked-SDK transcription attempt."""

    def __init__(self, first_frame):
        self.first_frame = first_frame
        self.sent = []
        self.task_id = None
        self._has_task_id = asyncio.Event()
        self.transport = SimpleNamespace(abort=lambda: None)

    async def send(self, message):
        frame = json.loads(message)
        self.sent.append(frame)
        if self.task_id is None and "task_id" in frame:
            self.task_id = frame["task_id"]
            self._has_task_id.set()

    async def recv(self):
        await self._has_task_id.wait()
        return json.dumps({"task_id": self.task_id, **self.first_frame})


class _SDKConnection:
    """What ``websockets.connect(...)`` returns: an async context manager."""

    def __init__(self, websocket):
        self.websocket = websocket

    async def __aenter__(self):
        return self.websocket

    async def __aexit__(self, *exc_info):
        return False


def _patch_sdk_transport(monkeypatch, audio_path, connect):
    """Replace only the SDK transport/metrics seams, keep the SDK code paths."""

    async def _transcode(path, encoding):
        return b"transcoded-flac-bytes"

    async def _count_decoded_samples(data, encoding):
        return 16000

    monkeypatch.setattr(sdk_client, "_get_health", _healthy_health_check)
    monkeypatch.setattr(sdk_client, "_transcode", _transcode)
    monkeypatch.setattr(sdk_client, "_count_decoded_samples", _count_decoded_samples)
    monkeypatch.setattr(sdk_client.websockets, "connect", connect)
    audio_path.write_bytes(b"pretend audio")
    return audio_path


def test_documented_max_retries_matches_recorded_sdk_attempts(monkeypatch, tmp_path):
    """The example config describes the attempt counts recorded below.

    Both paths go through the real SDK code with only its transport seam
    replaced:

    - a transport connection error: the SDK reports ``connection_lost`` with
      ``retryable=False``, so exactly one attempt is made even though the
      example config used to call this a connection retry count;
    - a server ``retryable`` error frame: the SDK passes ``retryable`` through,
      so the wrapper stops at ``max_retries`` total attempts (not one more).
    """
    connects = []

    def _refusing_connect(url, **options):
        connects.append(url)
        raise ConnectionRefusedError("connection refused by the sandbox peer")

    audio = _patch_sdk_transport(monkeypatch, tmp_path / "audio.flac", _refusing_connect)
    client = _make_client(max_retries=3, retry_delay=7)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as sleep:
        success, files = client.transcribe_file(str(audio), output_base="audio")

    assert (success, files) == (False, [])
    assert len(connects) == 1
    assert client.last_failure_detail.startswith("code=connection_lost")
    sleep.assert_not_called()

    connections = []

    def _server_busy_connect(url, **options):
        connection = _SDKConnection(
            _ScriptedSDKWebSocket(
                {"type": "error", "code": "overloaded", "message": "busy", "retryable": True}
            )
        )
        connections.append(connection)
        return connection

    retry_audio = _patch_sdk_transport(
        monkeypatch, tmp_path / "retry.flac", _server_busy_connect
    )
    retry_client = _make_client(max_retries=3, retry_delay=7)

    with patch(
        "video_transcript_api.transcriber.capswriter_client.time.sleep"
    ) as retry_sleep:
        retry_success, retry_files = retry_client.transcribe_file(
            str(retry_audio), output_base="retry"
        )

    assert (retry_success, retry_files) == (False, [])
    assert len(connections) == 3
    retry_delays = [entry.args[0] for entry in retry_sleep.call_args_list]
    assert len(retry_delays) == 2
    assert 5.25 <= retry_delays[0] <= 7.0
    assert 10.5 <= retry_delays[1] <= 14.0
    assert retry_client.last_failure_detail.startswith("code=overloaded")

    comment = next(
        row for row in _capswriter_example_block().splitlines() if '"max_retries"' in row
    ).split("//", 1)[1]
    assert "总尝试次数" in comment
    assert "attempts cap" in comment
    assert "连接最大重试次数" not in comment
    assert "connection retries" not in comment


def _capswriter_example_block():
    text = (PROJECT_ROOT / "config" / "config.example.jsonc").read_text(encoding="utf-8")
    start = text.index('"capswriter": {')
    end = text.index("}", text.index('"server_url"', start))
    return text[start:end]


def test_example_config_has_no_removed_asr_keys():
    """#457: the example must not advertise keys that do nothing."""
    text = (PROJECT_ROOT / "config" / "config.example.jsonc").read_text(encoding="utf-8")

    assert '"connection_timeout"' not in text
    assert '"enable_hot_words"' not in text
