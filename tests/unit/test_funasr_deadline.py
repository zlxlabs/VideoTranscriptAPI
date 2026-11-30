#!/usr/bin/env python
# -*- coding: utf-8
"""
Regression tests for FunASR single total_timeout deadline (#347).
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from video_transcript_api.transcriber import funasr_client as fc
from video_transcript_api.transcriber.funasr_client import (
    FunASRSpeakerClient,
    FunASRTimeout,
)

WELCOME = {"type": "connected", "data": {"message": "ok"}}


class FakeWS:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def recv(self):
        if not self.incoming:
            raise ConnectionError("FakeWS: no more scripted messages")
        item = self.incoming.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self):
        pass


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start
        self.sleeps = []

    def now(self):
        return self.t

    async def sleep(self, duration):
        self.sleeps.append(duration)
        self.t += max(duration, 0)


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
    monkeypatch.setattr(fc, "load_config", lambda: cfg or DEFAULT_CFG)
    monkeypatch.setattr(
        fc,
        "get_terminology_db",
        lambda: SimpleNamespace(export_correct_terms=lambda: []),
    )
    monkeypatch.setattr(fc.requests, "get", lambda *a, **k: None)

    if callable(sessions):
        factory = sessions
    else:
        seq = list(sessions)

        def factory():
            return seq.pop(0)

    async def fake_connect(*args, **kwargs):
        return factory()

    monkeypatch.setattr(fc.websockets, "connect", fake_connect)
    monkeypatch.setattr(fc.asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(fc.time, "time", clock.now)

    return FunASRSpeakerClient()


def run(client, audio_path):
    return asyncio.run(client.transcribe_with_speaker_recognition(str(audio_path)))


def small_file(tmp_path):
    p = tmp_path / "audio.mp3"
    p.write_bytes(b"x" * 1024)
    return p


def big_file(tmp_path):
    p = tmp_path / "audio_big.mp3"
    p.write_bytes(b"y" * (6 * 1024 * 1024))
    return p


def result_payload(text="done"):
    return {"segments": [{"speaker": "A", "text": text}], "speakers": ["A"]}


def batch(items):
    return {"type": "task_status_batch", "data": {"items": items}}


def cfg_with(**overrides):
    cfg = {"funasr_spk_server": dict(DEFAULT_CFG["funasr_spk_server"])}
    cfg["funasr_spk_server"].update(overrides)
    return cfg


def test_late_first_delay_does_not_wait_full_120(monkeypatch, tmp_path):
    """total_timeout=10, estimated 120s first delay: must not accept result."""
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        {"type": "task_queued", "data": {"task_id": "t1", "estimated_wait_seconds": 120}},
        batch([{"task_id": "t1", "status": "completed", "result": result_payload()}]),
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=10))

    with pytest.raises(FunASRTimeout, match="FUNASR-DEADLINE-EXCEEDED"):
        run(client, small_file(tmp_path))

    assert max(clock.sleeps) <= 10


def test_completed_after_deadline_rejected(monkeypatch, tmp_path):
    """Poll returns completed only after virtual time passes total_timeout."""
    clock = FakeClock()

    class DeadlineWS(FakeWS):
        async def recv(self):
            if self.incoming and self.incoming[0] == "__LATE_COMPLETE__":
                clock.t = clock.t + 20
                self.incoming.pop(0)
                return json.dumps(
                    batch([{"task_id": "t1", "status": "completed", "result": result_payload()}])
                )
            return await super().recv()

    ws = DeadlineWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        {"type": "upload_complete", "data": {}},
        "__LATE_COMPLETE__",
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=10, poll_interval=2))

    with pytest.raises(FunASRTimeout, match="FUNASR-DEADLINE-EXCEEDED"):
        run(client, small_file(tmp_path))


def test_task_complete_push_after_deadline_rejected(monkeypatch, tmp_path):
    clock = FakeClock()

    class LatePushWS(FakeWS):
        async def recv(self):
            if self.incoming and self.incoming[0] == "__LATE_PUSH__":
                clock.t = clock.t + 20
                self.incoming.pop(0)
                return json.dumps(
                    {
                        "type": "task_complete",
                        "data": {"task_id": "t1", "result": result_payload("late")},
                    }
                )
            return await super().recv()

    ws = LatePushWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        {"type": "upload_complete", "data": {}},
        "__LATE_PUSH__",
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=10))

    with pytest.raises(FunASRTimeout, match="FUNASR-DEADLINE-EXCEEDED"):
        run(client, small_file(tmp_path))


def test_chunked_post_upload_receive_respects_deadline(monkeypatch, tmp_path):
    clock = FakeClock()
    chunk_acks = [
        {"type": "chunk_received", "data": {"progress": (i + 1) / 6 * 100}}
        for i in range(6)
    ]

    class StallWS(FakeWS):
        async def recv(self):
            if self.incoming and self.incoming[0] == "__STALL__":
                clock.t = clock.t + 30
                self.incoming.pop(0)
                return json.dumps({"type": "upload_complete", "data": {"task_id": "tc"}})
            return await super().recv()

    ws = StallWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *chunk_acks,
        "__STALL__",
        batch([{"task_id": "tc", "status": "completed", "result": result_payload()}]),
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=10))

    with pytest.raises(FunASRTimeout, match="FUNASR-DEADLINE-EXCEEDED"):
        run(client, big_file(tmp_path))


def test_finalize_retry_sleep_bounded_by_deadline(monkeypatch, tmp_path):
    clock = FakeClock()
    chunk_acks = [
        {"type": "chunk_received", "data": {"progress": (i + 1) / 6 * 100}}
        for i in range(6)
    ]
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "tc"}},
        *chunk_acks,
        {"type": "queue_full", "data": {"task_id": "tc", "retry_after": 120}},
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=10))

    with pytest.raises(FunASRTimeout, match="FUNASR-DEADLINE-EXCEEDED"):
        run(client, big_file(tmp_path))

    assert all(duration <= 10 for duration in clock.sleeps)


def test_sufficient_budget_still_completes(monkeypatch, tmp_path):
    clock = FakeClock()
    ws = FakeWS([
        WELCOME,
        {"type": "upload_ready", "data": {"task_id": "t1"}},
        {"type": "task_queued", "data": {"task_id": "t1", "estimated_wait_seconds": 3}},
        batch([{"task_id": "t1", "status": "completed", "result": result_payload("ok")}]),
    ])
    client = make_client(monkeypatch, [ws], clock, cfg=cfg_with(total_timeout=120))

    out = run(client, small_file(tmp_path))
    assert out == result_payload("ok")

