"""Virtual-clock regressions through the public FunASR transcription entry."""

import asyncio
import json
import os
import socket as socket_module
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import requests
import websockets

from video_transcript_api.transcriber import funasr_client as fc

WELCOME = {"type": "connected", "data": {}}
READY = {"type": "upload_ready", "data": {"task_id": "t"}}
CHUNK_RECEIVED = {"type": "chunk_received"}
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

    @asynccontextmanager
    async def timeout(self, limit):
        self.limit = limit
        try:
            yield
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
        self.clock.waits.append(("send", self.clock.limit))
        self.clock.delay(self.send_delay)
        self.sent.append(json.loads(raw))

    async def recv(self):
        self.clock.waits.append(("recv", self.clock.limit))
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
        self.clock.waits.append(("close", self.clock.limit))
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
    monkeypatch.setattr(fc.asyncio, "timeout", clock.timeout)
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
    ws = Socket(clock, WELCOME, READY, CHUNK_RECEIVED, queued(120), (11, BATCH))
    with pytest.raises(fc.FunASRTimeout) as error:
        run(monkeypatch, audio, clock, [ws])
    assert clock.now == 10
    assert [frame["type"] for frame in ws.sent] == ["upload_request", "upload_chunk"]
    assert "FUNASR-DEADLINE-EXCEEDED" in str(error.value)


@pytest.mark.parametrize("frame", [CACHE, PUSH, BATCH], ids=["cache", "push", "batch"])
@pytest.mark.parametrize("arrival", [9.875, 10, 10.125], ids=["early", "equal", "late"])
def test_completion_deadline_boundary(monkeypatch, audio, frame, arrival):
    clock = Clock()
    frames = [WELCOME] if frame is CACHE else [WELCOME, READY, CHUNK_RECEIVED, queued()]
    ws = Socket(clock, *frames, (arrival, frame))
    if arrival < 10:
        assert run(monkeypatch, audio, clock, [ws]) == RESULT
    else:
        with pytest.raises(fc.FunASRTimeout):
            run(monkeypatch, audio, clock, [ws])
        assert ws.aborted
    assert clock.now == arrival


@pytest.mark.parametrize("total_chunks", [1, 6], ids=["small", "large"])
@pytest.mark.parametrize("retry_after", [None, 3, 8], ids=["first-response", "finalize", "no-budget"])
def test_chunked_receive_and_finalize_respect_remaining_budget(monkeypatch, audio, retry_after, total_chunks):
    if total_chunks > 1:
        with audio.open("wb") as file:
            file.truncate(total_chunks * 1024 * 1024)
    clock = Clock()
    frames = [WELCOME, READY, *[CHUNK_RECEIVED] * (total_chunks - 1), 2, CHUNK_RECEIVED]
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
    ws = Socket(clock, WELCOME, READY, CHUNK_RECEIVED, queued(), 30)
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


def test_wait_result_racing_with_external_cancel(monkeypatch):
    monkeypatch.setattr(fc, "load_config", dict)

    async def scenario():
        ready = asyncio.Event()
        result = asyncio.get_running_loop().create_future()

        def operation():
            ready.set()
            return result

        client = fc.FunASRSpeakerClient()
        task = asyncio.create_task(client._wait_within(operation, float("inf"), "receive"))
        await ready.wait()
        result.set_result("done")
        task.cancel("external")
        with pytest.raises(asyncio.CancelledError, match="external"):
            await task

    asyncio.run(scenario())


def test_transcribe_cancel_aborts_without_waiting_for_close(monkeypatch, audio):
    async def scenario():
        clock = Clock()
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock.now)
        monkeypatch.setattr(fc, "time", SimpleNamespace(monotonic=lambda: clock.now))
        monkeypatch.setattr(fc, "load_config", lambda: {"funasr_spk_server": {"total_timeout": 10}})
        waiting = asyncio.Event()
        ws = Socket(clock, WELCOME)
        recv_welcome = ws.recv

        async def recv():
            if not ws.sent:
                return await recv_welcome()
            waiting.set()
            await asyncio.Future()

        async def close():
            clock.now = 11
            await asyncio.Future()

        async def connect(*args, **kwargs):
            return ws

        monkeypatch.setattr(ws, "recv", recv)
        monkeypatch.setattr(ws, "close", close)
        monkeypatch.setattr(fc.websockets, "connect", connect)
        client = fc.FunASRSpeakerClient()
        task = asyncio.create_task(client.transcribe_with_speaker_recognition(audio))
        await waiting.wait()
        clock.now = 9
        task.cancel("external")
        with pytest.raises(asyncio.CancelledError, match="external"):
            await task
        assert clock.now == 9  # The deadline-crossing close was never entered.
        assert ws.aborted
        assert client.websocket is None

    asyncio.run(scenario())


@pytest.mark.parametrize("expire_before_send", [False, True], ids=["backpressure", "expired"])
def test_large_upload_write_starts_before_deadline(monkeypatch, tmp_path, expire_before_send):
    async def scenario():
        audio_path = tmp_path / "large.mp3"
        audio_path.write_bytes(os.urandom(5 * 1024 * 1024))
        budget = 10
        clock = Clock()
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", lambda: clock.now)
        monkeypatch.setattr(fc, "time", SimpleNamespace(time=loop.time, monotonic=loop.time))
        frames = []
        extension_offers = []
        writes = []
        blocked_writes = []
        client_finished = asyncio.Event()

        if expire_before_send:
            encode = fc.base64.b64encode

            def encode_after_deadline(data):
                clock.now = budget
                return encode(data)

            monkeypatch.setattr(fc, "base64", SimpleNamespace(b64encode=encode_after_deadline))

        async def process_request(connection, request):
            extension_offers.append(request.headers.get("Sec-WebSocket-Extensions"))

        async def session(websocket):
            await websocket.send(json.dumps(WELCOME))
            request = json.loads(await websocket.recv())
            frames.append(request["type"])
            websocket.transport.pause_reading()
            try:
                await websocket.send(json.dumps(READY))
                await client_finished.wait()
            finally:
                websocket.transport.resume_reading()

        async with websockets.serve(
            session,
            "127.0.0.1",
            0,
            max_size=10 * 1024 * 1024,
            process_request=process_request,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            original_connect = fc.websockets.connect

            async def traced_connect(url, **kwargs):
                connection = await original_connect(url, **kwargs)
                raw_socket = connection.transport.get_extra_info("socket")
                raw_socket.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_SNDBUF, 32768)
                original_write = connection.transport.write

                def expire():
                    blocked_writes.append(connection.paused and bool(connection.drain_waiters))
                    clock.now = budget

                def record_write(data):
                    if len(data) > 1024 * 1024:
                        writes.append(clock.now)
                        loop.call_soon(expire)  # Run after the sender starts waiting for drain.
                    return original_write(data)

                connection.transport.write = record_write
                return connection

            monkeypatch.setattr(fc.websockets, "connect", traced_connect)
            monkeypatch.setattr(
                fc,
                "load_config",
                lambda: {
                    "funasr_spk_server": {
                        "server_url": f"ws://127.0.0.1:{port}",
                        "max_retries": 1,
                        "total_timeout": budget,
                    }
                },
            )
            client = fc.FunASRSpeakerClient()
            try:
                with pytest.raises(fc.FunASRTimeout) as error:
                    await client.transcribe_with_speaker_recognition(audio_path)
            finally:
                client_finished.set()

        assert str(error.value) == "FUNASR-DEADLINE-EXCEEDED: send"
        assert isinstance(error.value.__cause__, TimeoutError) == (not expire_before_send)
        assert clock.now == budget
        assert writes == ([] if expire_before_send else [0])
        assert blocked_writes == ([] if expire_before_send else [True])
        assert extension_offers == [None]
        assert frames == ["upload_request"]
        assert client.websocket is None

    asyncio.run(scenario())


def test_terms_redirect_hops_keep_five_second_io_limits(monkeypatch, audio):
    clock = Clock()
    ws_welcome = {
        "type": "connected",
        "data": {
            "capabilities": {
                "schema_version": 1,
                "features": {"terms": True},
                "capability_id": "runtime-a",
            }
        },
    }
    ws = Socket(clock, ws_welcome, READY, CHUNK_RECEIVED, PUSH)
    urls = []
    io_limits = []

    async def redirected_get(client, url):
        started = clock.now
        targets = [url, url.replace("/capabilities", "/capability-result")]
        for target in targets:
            urls.append(target)
            io_limit = min(client.timeout.read, clock.limit - (clock.now - started))
            io_limits.append(io_limit)
            clock.delay(2.7, limit=io_limit)
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: ws_welcome["data"]["capabilities"],
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", redirected_get)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *args, **kwargs: pytest.fail("legacy requests path used"),
    )
    monkeypatch.setattr(
        fc,
        "get_terminology_db",
        lambda: SimpleNamespace(export_correct_terms=lambda: ["term"]),
    )

    assert run(monkeypatch, audio, clock, [ws], send_terms=True) == RESULT

    request = next(frame for frame in ws.sent if frame["type"] == "upload_request")
    assert urls == [
        "http://localhost:8767/capabilities",
        "http://localhost:8767/capability-result",
    ]
    assert io_limits == [5, 5]
    assert request["data"]["terms"] == ["term"]
    assert clock.now == pytest.approx(5.4)
