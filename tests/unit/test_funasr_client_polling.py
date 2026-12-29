#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Unit tests for the FunASR async-polling client (long-queue adaptation).

These tests pin the new client contract against the funASR server's
"async polling contract + admission control" update:

  upload --> task_id --> task_status_batch polling (drop tolerant)
  queue_full       -> back off per retry_after, finalize or resubmit by phase
  task_expired/... -> poll-miss, resubmit by file_hash
  connection drop  -> reconnect & resume polling, NO re-upload
  terminal set     -> completed/failed/timed_out/cancelled all recognized
  total deadline   -> hard cap across all phases/retries

The websocket layer is faked (FakeWS) and the clock is faked (FakeClock)
so no real sleeping or network happens. All console logging is English only.
"""

import asyncio
import base64
import hashlib
import json
import threading
import time
from types import SimpleNamespace

import pytest
import websockets
from loguru import logger as loguru_logger

from video_transcript_api.transcriber import funasr_client as fc
from video_transcript_api.transcriber.funasr_client import (
    FunASRSpeakerClient,
    FunASRFatal,
    FunASRTimeout,
)


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
WELCOME = {"type": "connected", "data": {"message": "ok"}}
CHUNK_RECEIVED = {"type": "chunk_received", "data": {"progress": 100}}


class FakeWS:
    """Scripted websocket. recv() pops the next scripted item.

    A scripted item that is an Exception (instance or class) is raised,
    modelling a mid-stream connection drop. Anything else is JSON-encoded.
    """

    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []
        self.closed = False
        self.transport = SimpleNamespace(abort=lambda: setattr(self, "closed", True))

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def recv(self):
        if not self.incoming:
            raise ConnectionError("FakeWS: no more scripted messages")
        item = self.incoming.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item()
        return json.dumps(item)

    async def close(self):
        self.closed = True

    @property
    def sent_types(self):
        return [m.get("type") for m in self.sent]


class FakeClock:
    """Deterministic clock; sleeping advances virtual time instead of waiting."""

    def __init__(self, start=1000.0):
        self.t = start
        self.sleeps = []

    def now(self):
        return self.t

    async def sleep(self, duration):
        self.sleeps.append(duration)
        self.t += max(duration, 0)


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
DEFAULT_CFG = {
    "funasr_spk_server": {
        "server_url": "ws://fake:8767",
        "max_retries": 3,
        "retry_delay": 5,
        "connection_timeout": 30,
        "poll_interval": 8,
        "poll_recv_timeout": 60,
        "total_timeout": 3600,
        "first_delay_fallback": 5,
    }
}


def make_client(monkeypatch, sessions, clock, cfg=None):
    """Build a client wired to scripted FakeWS sessions and a fake clock.

    `sessions` is either a list of FakeWS (returned in order on each connect)
    or a zero-arg factory returning a fresh FakeWS on each connect.
    """
    monkeypatch.setattr(fc, "load_config", lambda: cfg or DEFAULT_CFG)
    monkeypatch.setattr(
        fc,
        "get_terminology_db",
        lambda: SimpleNamespace(export_correct_terms=lambda: []),
    )
    http_calls = []
    async def fake_get(*args, **kwargs):
        http_calls.append((args, kwargs))

    monkeypatch.setattr(fc.httpx.AsyncClient, "get", fake_get)

    if callable(sessions):
        factory = sessions
    else:
        seq = list(sessions)

        def factory():
            return seq.pop(0)

    created = []

    async def fake_connect(*args, **kwargs):
        ws = factory()
        created.append(ws)
        return ws

    monkeypatch.setattr(fc.websockets, "connect", fake_connect)
    monkeypatch.setattr(fc.asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(fc, "time", SimpleNamespace(monotonic=clock.now))

    client = FunASRSpeakerClient()
    client._test_http_calls = http_calls
    return client, created


def run(client, audio_path):
    return asyncio.run(client.transcribe_with_speaker_recognition(str(audio_path)))


def small_file(tmp_path, size=128):
    p = tmp_path / "audio.mp3"
    p.write_bytes(b"x" * size)
    return p


def big_file(tmp_path):
    p = tmp_path / "audio_big.mp3"
    p.write_bytes(b"y" * (6 * 1024 * 1024))  # Six 1 MiB chunks.
    return p


def result_payload(text="hi"):
    return {"segments": [{"speaker": "A", "text": text}], "speakers": ["A"]}


def batch(items):
    return {"type": "task_status_batch", "data": {"items": items}}


# --------------------------------------------------------------------------- #
# T1 - cache hit at upload_request
# --------------------------------------------------------------------------- #
def test_cache_hit_returns_immediately(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([WELCOME, {"type": "task_complete", "data": {"result": result_payload()}}])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload()
    assert ws.sent_types == ["upload_request"]  # No chunk or finalize frame on a cache hit.
    upload = ws.sent[0]
    assert upload["data"] == {
        "file_name": "audio.mp3",
        "file_size": 128,
        "file_hash": hashlib.md5(b"x" * 128).hexdigest(),
        "chunk_size": 1024 * 1024,
        "total_chunks": 1,
        "upload_mode": "chunked",
        "output_format": "json",
        "force_refresh": False,
    }
    assert "terms" not in upload["data"]
    assert client._test_http_calls == []


# --------------------------------------------------------------------------- #
# T2 - one-chunk upload -> poll -> completed
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("size", [128, 0], ids=["small", "empty"])
def test_one_chunk_upload_then_poll_completed(monkeypatch, tmp_path, size):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        batch([{"task_id": "t1", "status": "completed", "result": result_payload("done")}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path, size))

    assert out == result_payload("done")
    payload = b"x" * size
    checksum = hashlib.md5(payload).hexdigest()
    assert ws.sent == [
        {"type": "upload_request", "data": {
            "file_name": "audio.mp3",
            "file_size": size,
            "file_hash": checksum,
            "chunk_size": 1024 * 1024,
            "total_chunks": 1,
            "upload_mode": "chunked",
            "output_format": "json",
            "force_refresh": False,
        }},
        {"type": "upload_chunk", "data": {
            "task_id": "t1",
            "chunk_index": 0,
            "chunk_size": size,
            "chunk_hash": checksum,
            "chunk_data": base64.b64encode(payload).decode(),
            "is_last": True,
        }},
        {"type": "task_status_batch", "data": {"task_ids": ["t1"]}},
    ]


# --------------------------------------------------------------------------- #
# T3 - chunked upload happy path
# --------------------------------------------------------------------------- #
def test_chunked_upload_then_poll_completed(monkeypatch, tmp_path):
    clock = FakeClock()
    chunk_acks = [
        {"type": "chunk_received", "data": {"progress": (i + 1) / 6 * 100}}
        for i in range(6)
    ]
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *chunk_acks,
        {"type": "upload_complete", "data": {}},
        batch([{"task_id": "tc", "status": "completed", "result": result_payload("chunk")}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, big_file(tmp_path))

    assert out == result_payload("chunk")
    assert ws.sent_types.count("upload_chunk") == 6


# --------------------------------------------------------------------------- #
# T4 - queue_full before upload -> back off per retry_after -> resubmit -> success
# --------------------------------------------------------------------------- #
def test_queue_full_backoff_and_resubmit(monkeypatch, tmp_path):
    clock = FakeClock()
    s1 = FakeWS([
        WELCOME,
        {"type": "queue_full", "data": {"retry_after": 30, "queue_size": 50, "max_queue_size": 50}},
    ])
    s2 = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t2"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        batch([{"task_id": "t2", "status": "completed", "result": result_payload("ok")}]),
    ])
    client, _ = make_client(monkeypatch, [s1, s2], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload("ok")
    assert 30 in clock.sleeps  # honored retry_after
    assert s1.sent_types == ["upload_request"]
    assert s2.sent_types == ["upload_request", "upload_chunk", "task_status_batch"]
    assert s2.sent[0] == s1.sent[0]


# --------------------------------------------------------------------------- #
# T5 - task_queued estimated_wait_seconds drives first poll delay (clamped)
# --------------------------------------------------------------------------- #
def test_estimated_wait_seconds_drives_first_delay(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tq"}},
        CHUNK_RECEIVED,
        {"type": "task_queued", "data": {"task_id": "tq", "queue_position": 3,
                                         "estimated_wait_seconds": 50}},
        batch([{"task_id": "tq", "status": "completed", "result": result_payload()}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    run(client, small_file(tmp_path))

    assert 50 in clock.sleeps  # first_delay taken from estimated_wait_seconds


# --------------------------------------------------------------------------- #
# T6 - terminal failure states raise (no infinite polling)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("terminal", ["failed", "timed_out", "cancelled"])
def test_terminal_states_raise(monkeypatch, tmp_path, terminal):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tf"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        batch([{"task_id": "tf", "status": terminal, "error": "boom"}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    with pytest.raises(FunASRFatal):
        run(client, small_file(tmp_path))


# --------------------------------------------------------------------------- #
# T7 - poll-miss (task_expired) -> resubmit by file_hash -> cache hit
# --------------------------------------------------------------------------- #
def test_poll_miss_resubmits_by_hash(monkeypatch, tmp_path):
    clock = FakeClock()
    s1 = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        batch([{"task_id": "t1", "status": None, "error": "task_expired"}]),
    ])
    s2 = FakeWS([
        WELCOME,
        {"type": "task_complete", "data": {"result": result_payload("cached")}},
    ])
    client, _ = make_client(monkeypatch, [s1, s2], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload("cached")
    assert s2.sent_types[0] == "upload_request"  # resubmitted by hash


# --------------------------------------------------------------------------- #
# T8 - connection drop mid-poll -> reconnect & resume poll, NO re-upload
# --------------------------------------------------------------------------- #
def test_drop_mid_poll_resumes_without_reupload(monkeypatch, tmp_path):
    clock = FakeClock()
    s1 = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        ConnectionError("dropped during poll"),
    ])
    s2 = FakeWS([
        WELCOME,
        batch([{"task_id": "t1", "status": "completed", "result": result_payload("resumed")}]),
    ])
    send_times = []
    send = s2.send

    async def timed_send(message):
        send_times.append(clock.now())
        await send(message)

    monkeypatch.setattr(s2, "send", timed_send)
    client, _ = make_client(monkeypatch, [s1, s2], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload("resumed")
    assert send_times == [1000 + client.first_delay_fallback + 1]
    # crucial: second session only polled, never re-uploaded
    assert "upload_request" not in s2.sent_types
    assert "upload_chunk" not in s2.sent_types
    assert s2.sent_types == ["task_status_batch"]


# --------------------------------------------------------------------------- #
# T9 - total_timeout is a hard cap across queue_full retries
# --------------------------------------------------------------------------- #
def test_total_timeout_raises(monkeypatch, tmp_path):
    clock = FakeClock()
    cfg = json_cfg(total_timeout=100)

    def factory():
        return FakeWS([
            WELCOME,
            {"type": "queue_full", "data": {"retry_after": 30}},
        ])

    client, _ = make_client(monkeypatch, factory, clock, cfg=cfg)

    with pytest.raises(FunASRTimeout):
        run(client, small_file(tmp_path))


# --------------------------------------------------------------------------- #
# T10 - stray pushes during poll are tolerated
# --------------------------------------------------------------------------- #
def test_stray_push_during_poll_tolerated(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        {"type": "task_progress", "data": {"progress": 42, "status": "processing"}},
        batch([{"task_id": "t1", "status": "completed", "result": result_payload("late")}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload("late")
    assert ws.sent_types.count("task_status_batch") >= 2


# --------------------------------------------------------------------------- #
# T11 - regression for the :272 KeyError (estimated_wait_minutes legacy/missing)
# --------------------------------------------------------------------------- #
def test_legacy_estimated_wait_minutes_no_keyerror(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        # only the OLD field present, in seconds-less form -> must not KeyError
        {"type": "task_queued", "data": {"task_id": "t1", "queue_position": 2,
                                         "estimated_wait_minutes": 5}},
        batch([{"task_id": "t1", "status": "completed", "result": result_payload()}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload()
    # 5 minutes -> 300s, clamped to the 120s ceiling
    assert 120 in clock.sleeps


def test_queue_ack_without_any_wait_field(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "task_queued", "data": {"task_id": "t1"}},  # no wait field at all
        batch([{"task_id": "t1", "status": "completed", "result": result_payload()}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path))
    assert out == result_payload()
    assert 5 in clock.sleeps  # first_delay_fallback


# --------------------------------------------------------------------------- #
# T12 - sparse completed item (defensive .get, no KeyError)
# --------------------------------------------------------------------------- #
def test_sparse_completed_item_no_keyerror(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        CHUNK_RECEIVED,
        {"type": "upload_complete", "data": {}},
        # completed item missing progress/srt_content/error keys
        batch([{"task_id": "t1", "status": "completed", "result": result_payload()}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, small_file(tmp_path))
    assert out == result_payload()


# --------------------------------------------------------------------------- #
# T13 - chunked queue_full -> finalize_upload retry, NO chunk re-transmit
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("file_factory", "total_chunks"), [(small_file, 1), (big_file, 6)], ids=["small", "large"]
)
def test_chunked_queue_full_finalize_no_retransmit(monkeypatch, tmp_path, file_factory, total_chunks):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *[CHUNK_RECEIVED] * total_chunks,
        {"type": "queue_full", "data": {"task_id": "tc", "retry_after": 20,
                                        "queue_size": 50, "max_queue_size": 50}},
        # finalize_upload retry is admitted this time
        {"type": "upload_complete", "data": {"task_id": "tc"}},
        batch([{"task_id": "tc", "status": "completed", "result": result_payload("fin")}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, file_factory(tmp_path))

    assert out == result_payload("fin")
    assert 20 in clock.sleeps  # honored retry_after
    assert ws.sent_types == [
        "upload_request", *["upload_chunk"] * total_chunks, "finalize_upload", "task_status_batch"
    ]
    fin = next(m for m in ws.sent if m["type"] == "finalize_upload")
    assert fin["data"] == {"task_id": "tc"}


def test_chunked_queue_full_finalize_twice_then_success(monkeypatch, tmp_path):
    clock = FakeClock()
    chunk_acks = [{"type": "chunk_received", "data": {"progress": 100}} for _ in range(6)]
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *chunk_acks,
        {"type": "queue_full", "data": {"task_id": "tc", "retry_after": 15}},
        {"type": "queue_full", "data": {"task_id": "tc", "retry_after": 15}},
        {"type": "upload_complete", "data": {"task_id": "tc"}},
        batch([{"task_id": "tc", "status": "completed", "result": result_payload()}]),
    ])
    client, _ = make_client(monkeypatch, [ws], clock)

    out = run(client, big_file(tmp_path))

    assert out == result_payload()
    assert ws.sent_types.count("finalize_upload") == 2
    assert ws.sent_types.count("upload_chunk") == 6     # still no re-transmit


@pytest.mark.parametrize("error", ["task_expired", "task_not_found", "session_not_found"])
def test_chunked_finalize_session_lost_falls_back_to_reupload(monkeypatch, tmp_path, error):
    clock = FakeClock()
    chunk_acks = [{"type": "chunk_received", "data": {"progress": 100}} for _ in range(6)]
    s1 = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *chunk_acks,
        {"type": "queue_full", "data": {"task_id": "tc", "retry_after": 10}},
        # The task or upload session is no longer available.
        {"type": "error", "data": {"error": error}},
    ])
    s2 = FakeWS([
        WELCOME,
        {"type": "task_complete", "data": {"result": result_payload("recovered")}},
    ])
    client, _ = make_client(monkeypatch, [s1, s2], clock)

    out = run(client, big_file(tmp_path))

    assert out == result_payload("recovered")
    assert clock.sleeps == [10, 1]  # Queue backoff, then the poll-miss resubmit delay.
    assert s1.sent_types == ["upload_request", *["upload_chunk"] * 6, "finalize_upload"]
    assert s2.sent == [s1.sent[0]]  # Same upload request (including file_hash), then cache hit.


@pytest.mark.parametrize("retry_after", [None, 10], ids=["after-chunk", "after-finalize"])
@pytest.mark.parametrize("error", ["file_hash_mismatch", "upload_error"])
def test_small_upload_fatal_error_raises_without_resubmitting(monkeypatch, tmp_path, error, retry_after):
    clock = FakeClock()
    responses = [WELCOME, {"type": "upload_ready", "data": {"task_id": "tc"}}, CHUNK_RECEIVED]
    if retry_after is not None:
        responses.append({"type": "queue_full", "data": {"retry_after": retry_after}})
    responses.append({"type": "error", "data": {"error": error}})
    first = FakeWS(responses)
    second = FakeWS([WELCOME, {"type": "task_complete", "data": {"result": result_payload()}}])
    client, opened = make_client(monkeypatch, [first, second], clock)

    with pytest.raises(FunASRFatal, match=error):
        run(client, small_file(tmp_path))

    assert opened == [first]
    assert second.sent == []
    expected_types = ["upload_request", "upload_chunk"]
    if retry_after is not None:
        expected_types.append("finalize_upload")
    assert first.sent_types == expected_types
    assert clock.sleeps == ([] if retry_after is None else [retry_after])


@pytest.mark.parametrize("error", ["upload_error", "chunk_hash_mismatch", "file_hash_mismatch"])
def test_chunk_ack_fatal_error_raises_without_resubmitting(monkeypatch, tmp_path, error):
    clock = FakeClock()
    # The first chunk is rejected outright; nothing after it may be sent.
    first = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        {"type": "error", "data": {"error": error}},
    ])
    # A successful resubmit is available so a wrongful retry cannot hide behind
    # an exhausted script or the total deadline.
    second = FakeWS([WELCOME, {"type": "task_complete", "data": {"result": result_payload()}}])
    client, opened = make_client(monkeypatch, [first, second], clock)

    with pytest.raises(FunASRFatal, match=error):
        run(client, big_file(tmp_path))

    assert opened == [first]
    assert second.sent == []
    assert first.sent_types == ["upload_request", "upload_chunk"]
    assert clock.sleeps == []


def test_chunk_ack_session_lost_falls_back_to_reupload(monkeypatch, tmp_path):
    clock = FakeClock()
    first = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        CHUNK_RECEIVED,
        {"type": "error", "data": {"error": "session_not_found"}},
    ])
    second = FakeWS([WELCOME, {"type": "task_complete", "data": {"result": result_payload("recovered")}}])
    client, opened = make_client(monkeypatch, [first, second], clock)

    out = run(client, small_file(tmp_path))

    assert out == result_payload("recovered")
    assert opened == [first, second]
    assert first.sent_types == ["upload_request", "upload_chunk"]
    assert second.sent == [first.sent[0]]  # Same upload request (including file_hash), then cache hit.
    assert clock.sleeps == [1]  # The poll-miss resubmit delay only.


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def json_cfg(**overrides):
    cfg = {"funasr_spk_server": dict(DEFAULT_CFG["funasr_spk_server"])}
    cfg["funasr_spk_server"].update(overrides)
    return cfg


# --------------------------------------------------------------------------- #
# Upstream auth handshake (#388)
#
# funasr_spk_server PR #60 (c0998b76) locked this sequence:
#   server -> auth_required
#   client -> {"type": "auth", "data": {"token": "<JWT>"}}
#   server -> auth_success
#   server -> connected
# A server without auth sends ``connected`` first and must behave as before.
# These peer doubles are real local WebSocket servers, so the client's first
# frame and the handshake order are captured off the wire.
# --------------------------------------------------------------------------- #
AUTH_REQUIRED = {"type": "auth_required", "data": {"message": "token required"}}
AUTH_SUCCESS = {"type": "auth_success", "data": {"message": "ok"}}
AUTH_FAILED = {"type": "auth_failed", "data": {"message": "invalid token"}}
CONNECTED_WITH_TERMS = {
    "type": "connected",
    "data": {
        "message": "ok",
        "capabilities": {
            "schema_version": 1,
            "features": {"terms": True},
            "capability_id": "cap-local-1",
        },
    },
}


class ControlledPeer:
    """Real local WebSocket peer driven by a scripted action list.

    ``("send", frame)`` pushes a frame, ``("recv", None)`` records the next
    frame the client sends, ``("stall", seconds)`` keeps the socket open and
    silent so the client's deadline is what ends the wait, and ``("stall",
    None)`` holds it open until the peer exits (capped at 5s).
    """

    def __init__(self, script):
        self.script = script
        self.received = []
        self.port = None
        self._ready = threading.Event()
        self._loop = None
        self._stop = None
        self._thread = None

    async def _handle(self, websocket):
        for action, payload in self.script:
            if action == "send":
                await websocket.send(json.dumps(payload))
            elif action == "recv":
                self.received.append(json.loads(await websocket.recv()))
            elif action == "stall":
                if payload is None:
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(payload)

    async def _serve(self):
        async with websockets.serve(
            self._handle, "127.0.0.1", 0, max_size=10 * 1024 * 1024
        ) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._stop = asyncio.Event()
            self._ready.set()
            await self._stop.wait()

    def __enter__(self):
        def _run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self._serve())
            finally:
                self._loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5), "local FunASR peer failed to start"
        return self

    def __exit__(self, *exc_info):
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=10)
        return False


def _client_for(monkeypatch, port, **section):
    config = {
        "funasr_spk_server": {
            "server_url": f"ws://127.0.0.1:{port}",
            "max_retries": 1,
            **section,
        }
    }
    monkeypatch.setattr(fc, "load_config", lambda: config)
    monkeypatch.setattr(
        fc, "get_terminology_db", lambda: SimpleNamespace(export_correct_terms=lambda: [])
    )
    return FunASRSpeakerClient()


async def _connect_then_close(client, deadline):
    """Connect and close inside one loop: a websocket belongs to its loop."""
    try:
        return await client.connect_to_server(deadline)
    finally:
        await client.disconnect_from_server(deadline)


def test_auth_handshake_sends_managed_token_as_first_frame(monkeypatch):
    """Token goes out as the first frame, only after ``auth_required``.

    The control case in the same test pins that a server which does not ask
    for auth receives no auth frame (legacy path unchanged), and that the
    terms capability probe still reads the ``connected`` frame.
    """
    token = "managed-jwt-8f1c"
    with ControlledPeer(
        [("send", AUTH_REQUIRED), ("recv", None), ("send", AUTH_SUCCESS), ("send", CONNECTED_WITH_TERMS)]
    ) as peer:
        client = _client_for(monkeypatch, peer.port, auth_token=token)
        probed = []

        async def _supports_terms(self, ws_capabilities, deadline):
            probed.append(ws_capabilities)
            return True

        monkeypatch.setattr(FunASRSpeakerClient, "_supports_terms", _supports_terms)
        client._requested_terms = ["transformer"]
        deadline = time.monotonic() + 10

        assert asyncio.run(_connect_then_close(client, deadline)) is True

    assert peer.received == [{"type": "auth", "data": {"token": token}}]
    assert probed == [CONNECTED_WITH_TERMS["data"]["capabilities"]]
    assert client._connection_terms == ["transformer"]

    with ControlledPeer([("send", CONNECTED_WITH_TERMS)]) as legacy_peer:
        legacy_client = _client_for(monkeypatch, legacy_peer.port, auth_token=token)
        deadline = time.monotonic() + 10

        assert asyncio.run(_connect_then_close(legacy_client, deadline)) is True

    assert legacy_peer.received == []


def test_auth_required_without_credential_terminates_inside_the_deadline(monkeypatch):
    """No credential means a fast, attributed refusal; a stalled auth exchange
    is still bounded by the existing total deadline."""
    with ControlledPeer([("send", AUTH_REQUIRED), ("stall", None)]) as peer:
        client = _client_for(monkeypatch, peer.port)
        deadline = time.monotonic() + 10

        with pytest.raises(FunASRFatal, match="funasr-auth-rejected"):
            asyncio.run(_connect_then_close(client, deadline))

    assert peer.received == []

    with ControlledPeer(
        [("send", AUTH_REQUIRED), ("recv", None), ("stall", None)]
    ) as stalled_peer:
        stalled_client = _client_for(monkeypatch, stalled_peer.port, auth_token="test-funasr-auth-token")
        deadline = time.monotonic() + 0.3

        with pytest.raises(FunASRTimeout):
            asyncio.run(_connect_then_close(stalled_client, deadline))


def test_auth_rejected_terminates_before_any_business_frame(monkeypatch):
    """A refused token stops the client and never leaks the token into logs.

    Only this project's own log records are inspected: ``websockets`` dumps raw
    frames on its own DEBUG logger, which is the transport's business and stays
    below the production INFO level.
    """
    token = "managed-jwt-5c2f"
    log_lines = []

    def _sink(message):
        if message.record["name"].startswith("video_transcript_api"):
            log_lines.append(str(message))

    sink_id = loguru_logger.add(_sink, level="DEBUG")
    try:
        with ControlledPeer(
            [("send", AUTH_REQUIRED), ("recv", None), ("send", AUTH_FAILED), ("stall", None)]
        ) as peer:
            client = _client_for(monkeypatch, peer.port, auth_token=token)
            deadline = time.monotonic() + 10

            with pytest.raises(FunASRFatal, match="funasr-auth-rejected"):
                asyncio.run(_connect_then_close(client, deadline))
    finally:
        loguru_logger.remove(sink_id)

    assert peer.received == [{"type": "auth", "data": {"token": token}}]
    assert any("funasr-auth-rejected" in line for line in log_lines)
    assert all(token not in line for line in log_lines)


def test_upload_extension_contract_allows_whitelist_verbatim_and_rejects_unsupported(
    monkeypatch, tmp_path
):
    """#452: chunked uploads allow the server whitelist verbatim, fail-fast otherwise."""
    allowed_small = [
        ".wav", ".mp3", ".mp4", ".m4a", ".flac", ".aac", ".ogg", ".opus", ".webm",
        ".WAV", ".Mp3", ".OpUs",
    ]
    for ext in allowed_small:
        media = tmp_path / f"small{ext}"
        media.write_bytes(b"s" * 512)
        with ControlledPeer(
            [
                ("send", WELCOME),
                ("recv", None),
                ("send", {"type": "task_complete", "data": {"result": result_payload()}}),
            ]
        ) as peer:
            client = _client_for(monkeypatch, peer.port)
            out = asyncio.run(client.transcribe_with_speaker_recognition(str(media)))
        assert out == result_payload()
        assert len(peer.received) == 1
        assert peer.received[0]["type"] == "upload_request"
        assert peer.received[0]["data"]["file_name"] == media.name
        assert peer.received[0]["data"]["upload_mode"] == "chunked"
        assert peer.received[0]["data"]["total_chunks"] == 1

    chunk_bytes = b"c" * (5 * 1024 * 1024 + 1024)
    for ext in (".wav", ".MP3", ".webm"):
        media = tmp_path / f"chunked{ext}"
        media.write_bytes(chunk_bytes)
        with ControlledPeer(
            [
                ("send", WELCOME),
                ("recv", None),
                ("send", {"type": "task_complete", "data": {"result": result_payload()}}),
            ]
        ) as peer:
            client = _client_for(monkeypatch, peer.port)
            out = asyncio.run(client.transcribe_with_speaker_recognition(str(media)))
        assert out == result_payload()
        assert len(peer.received) == 1
        assert peer.received[0]["type"] == "upload_request"
        assert peer.received[0]["data"]["upload_mode"] == "chunked"
        assert peer.received[0]["data"]["file_name"] == media.name

    # Also verify full chunked upload flow succeeds for an allowed extension via real WS peer
    full_chunked = tmp_path / "full_chunk.M4A"
    full_chunked.write_bytes(chunk_bytes)
    with ControlledPeer(
        [
            ("send", WELCOME),
            ("recv", None),
            ("send", {"type": "upload_ready", "data": {"task_id": "tc-452"}}),
            *[
                step
                for i in range(6)
                for step in (
                    ("recv", None),
                    ("send", {"type": "chunk_received", "data": {"progress": (i + 1) * 16.0}}),
                )
            ],
            ("send", {"type": "upload_complete", "data": {}}),
            ("recv", None),
            ("send", batch([{"task_id": "tc-452", "status": "completed", "result": result_payload("chunked-ok")}])),
        ]
    ) as peer:
        client = _client_for(monkeypatch, peer.port, first_delay_fallback=0)
        out = asyncio.run(client.transcribe_with_speaker_recognition(str(full_chunked)))
    assert out == result_payload("chunked-ok")
    assert peer.received[0]["data"]["file_name"] == "full_chunk.M4A"

    # Disallowed extensions and no-suffix files at both small and large sizes
    for name, payload in (
        ("segment.m4s", b"x" * 512),
        ("video.mkv", b"x" * 512),
        ("no_extension_file", b"x" * 512),
        (".wav", b"x" * 512),
        ("large_segment.M4S", chunk_bytes),
        ("large_video.MKV", chunk_bytes),
        ("large_no_ext", chunk_bytes),
    ):
        bad_dir = tmp_path / f"bad_{len(name)}_{len(payload)}"
        bad_dir.mkdir(exist_ok=True)
        bad_media = bad_dir / name
        bad_media.write_bytes(payload)

        log_records = []
        sink_id = loguru_logger.add(
            lambda m: log_records.append((m.record["level"].name, str(m)))
            if m.record["name"].startswith("video_transcript_api")
            else None,
            level="WARNING",
        )
        try:
            with ControlledPeer(
                [
                    ("send", WELCOME),
                    ("recv", None),
                    ("send", {"type": "task_complete", "data": {"result": result_payload()}}),
                ]
            ) as peer:
                client = _client_for(monkeypatch, peer.port)
                with pytest.raises(FunASRFatal, match="funasr-unsupported-media-format"):
                    asyncio.run(client.transcribe_with_speaker_recognition(str(bad_media)))
                assert peer.received == []

                with pytest.raises(FunASRFatal, match="funasr-unsupported-media-format"):
                    asyncio.run(
                        client._submit(
                            bad_media,
                            bad_media.stat().st_size,
                            "deadbeef",
                            "json",
                            False,
                            time.monotonic() + 10,
                        )
                    )
        finally:
            loguru_logger.remove(sink_id)

        assert any(
            lvl == "WARNING" and "funasr-unsupported-media-format" in line
            for lvl, line in log_records
        ), log_records
