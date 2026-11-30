"""Virtual-clock regressions through the public FunASR transcription entry."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
import requests

from video_transcript_api.transcriber import funasr_client as fc

WELCOME = {"type": "connected", "data": {}}
READY = {"type": "upload_ready", "data": {"task_id": "t"}}
RESULT = {"segments": [{"speaker": "A", "text": "done"}]}
CACHE = {"type": "task_complete", "data": {"result": RESULT}}
PUSH = {"type": "task_complete", "data": {"task_id": "t", "result": RESULT}}
BATCH = {"type": "task_status_batch", "data": {"items": [dict(PUSH["data"], status="completed")]}}


class Clock:
    now = 0.0
    limit = None

    def __init__(self):
        self.waits = []
        self.opens = []
        self.sleeps = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    async def wait_for(self, operation, timeout):
        self.waits.append((operation.cr_code.co_name, timeout))
        self.limit = timeout
        try:
            return await operation
        finally:
            self.limit = None

    def delay(self, seconds, limit=None):
        limit = self.limit if limit is None else limit
        if limit is not None and seconds >= limit:
            self.now += limit
            raise TimeoutError
        self.now += seconds


class Socket:
    def __init__(self, clock, *frames, send_delay=0, close_delay=0):
        self.clock = clock
        self.frames = iter(frames)
        self.send_delay = send_delay
        self.close_delay = close_delay
        self.sent = []
        self.aborted = False
        self.transport = SimpleNamespace(abort=self.abort)

    def abort(self):
        self.aborted = True

    async def send(self, raw):
        self.clock.delay(self.send_delay)
        self.sent.append(json.loads(raw))

    async def recv(self):
        frame = next(self.frames)
        if isinstance(frame, Exception):
            raise frame
        if isinstance(frame, (int, float)):
            self.clock.delay(frame)
            frame = next(self.frames)
        if isinstance(frame, tuple):
            self.clock.now, frame = frame  # Timer and delivery race: recv wins scheduling.
        return json.dumps(frame)

    async def close(self):
        self.clock.delay(self.close_delay)


def run(monkeypatch, path, clock, sessions, **config):
    opens = iter(sessions)

    async def connect(url, open_timeout=10, **kwargs):
        clock.opens.append(open_timeout)
        item = next(opens)
        if isinstance(item, (int, float)):
            clock.delay(item, open_timeout)
            item = next(opens)
        return item

    monkeypatch.setattr(fc, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    monkeypatch.setattr(fc.asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(fc.asyncio, "wait_for", clock.wait_for)
    monkeypatch.setattr(fc.websockets, "connect", connect)
    monkeypatch.setattr(fc, "load_config", lambda: {"funasr_spk_server": dict(total_timeout=10, **config)})
    return asyncio.run(fc.FunASRSpeakerClient().transcribe_with_speaker_recognition(path))


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "audio.mp3"
    path.write_bytes(b"audio")
    return path


def queued(delay=1):
    return {"type": "task_queued", "data": {"task_id": "t", "estimated_wait_seconds": delay}}


def test_late_first_delay_does_not_wait_full_120(monkeypatch, audio):
    clock = Clock()
    ws = Socket(clock, WELCOME, READY, queued(120), (11, BATCH))
    with pytest.raises(fc.FunASRTimeout) as error:
        run(monkeypatch, audio, clock, [ws])
    assert clock.now == 10
    assert [frame["type"] for frame in ws.sent] == ["upload_request", "upload_data"]
    assert "FUNASR-DEADLINE-EXCEEDED" in str(error.value)


@pytest.mark.parametrize("frame", [CACHE, PUSH, BATCH], ids=["cache", "push", "batch"])
@pytest.mark.parametrize("arrival", [9.875, 10, 10.125], ids=["early", "equal", "late"])
def test_completion_deadline_boundary(monkeypatch, audio, frame, arrival):
    clock = Clock()
    frames = [WELCOME] if frame is CACHE else [WELCOME, READY, queued()]
    ws = Socket(clock, *frames, (arrival, frame))
    if arrival < 10:
        assert run(monkeypatch, audio, clock, [ws]) == RESULT
    else:
        with pytest.raises(fc.FunASRTimeout):
            run(monkeypatch, audio, clock, [ws])
        assert ws.aborted
    assert clock.now == arrival


@pytest.mark.parametrize("retry_after", [None, 3, 8], ids=["first-response", "finalize", "no-budget"])
def test_chunked_receive_and_finalize_respect_remaining_budget(monkeypatch, audio, retry_after):
    with audio.open("wb") as file:
        file.truncate(6 * 1024 * 1024)
    clock = Clock()
    frames = [WELCOME, READY, *[{"type": "chunk_received"}] * 5, 2, {"type": "chunk_received"}]
    if retry_after is not None:
        frames.append({"type": "queue_full", "data": {"retry_after": retry_after}})
    ws = Socket(clock, *frames, 30, PUSH)
    with pytest.raises(fc.FunASRTimeout):
        run(monkeypatch, audio, clock, [ws])
    assert clock.now == (2 if retry_after == 8 else 10)
    sent = [frame for frame in ws.sent if frame["type"] == "finalize_upload"]
    assert sent == ([{"type": "finalize_upload", "data": {"task_id": "t"}}] if retry_after == 3 else [])
    assert [timeout for op, timeout in clock.waits if op == "recv"][-1] == (5 if retry_after == 3 else 8)
    assert clock.sleeps == ([3] if retry_after == 3 else [])


@pytest.mark.parametrize("stage", ["send", "close"])
def test_stalled_socket_aborts_at_deadline(monkeypatch, audio, stage):
    clock = Clock()
    ws = Socket(clock, WELCOME, (7, CACHE), **{f"{stage}_delay": 30})
    with pytest.raises(fc.FunASRTimeout) as error:
        run(monkeypatch, audio, clock, [ws])
    assert isinstance(error.value.__cause__, TimeoutError)
    assert clock.now == 10
    assert ws.aborted
    assert clock.waits[-1] == (stage, 10 if stage == "send" else 3)
    assert [frame["type"] for frame in ws.sent] == ([] if stage == "send" else ["upload_request"])


@pytest.mark.parametrize("stage", ["handshake", "welcome", "reconnect", "poll"])
def test_connection_deadline_does_not_retry_total_timeout(monkeypatch, audio, stage):
    clock = Clock()
    ws = Socket(clock, WELCOME, READY, queued(), 30)
    sessions = {
        "handshake": [30],
        "welcome": [Socket(clock, 30, WELCOME)],
        "reconnect": [ws, 30],
        "poll": [ws],
    }[stage]
    with pytest.raises(fc.FunASRTimeout) as error:
        run(monkeypatch, audio, clock, sessions, poll_recv_timeout=2 if stage == "reconnect" else 60)
    assert isinstance(error.value.__cause__, TimeoutError)
    assert clock.now == 10
    assert clock.opens == ([10, 6] if stage == "reconnect" else [10])
    assert clock.sleeps == {"reconnect": [1, 1], "poll": [1]}.get(stage, [])


def test_slow_terms_probe_does_not_send_upload(monkeypatch, audio):
    clock = Clock()
    ws = Socket(clock, (8, WELCOME), CACHE)
    urls = []

    async def slow_get(self, url):
        urls.append(url)
        clock.delay(5)

    monkeypatch.setattr(httpx.AsyncClient, "get", slow_get)
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: clock.delay(5))
    monkeypatch.setattr(fc, "get_terminology_db", lambda: SimpleNamespace(export_correct_terms=lambda: ["term"]))
    with pytest.raises(fc.FunASRTimeout) as error:
        run(monkeypatch, audio, clock, [ws], send_terms=True)
    assert isinstance(error.value.__cause__, TimeoutError)
    assert urls == ["http://localhost:8767/capabilities"]
    assert clock.now == 10
    assert not ws.sent
    assert ws.aborted
