"""Tests for the process-level CapsWriter concurrency gate (issue #601).

Console output is ASCII English only.
"""

import concurrent.futures
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_transcript_api.api.runtime_context import RuntimeContext
from video_transcript_api.api.services import transcription as transcription_facade
from video_transcript_api.api.services.transcription_asr_runner import (
    _run_standard_download_and_asr,
)
from video_transcript_api.api.services.transcription_youtube_fast_path import (
    _run_youtube_api_fast_path,
)
from video_transcript_api.utils import perf_tracker as perf_tracker_module
from video_transcript_api.utils.perf_tracker import PerfTracker


def _minimal_config(tmp_path: Path, max_concurrency: int | None = None) -> dict:
    config = {
        "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "token-ok"},
        "concurrent": {"max_workers": 4, "queue_size": 8, "llm_max_workers": 2},
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "llm": {
            "api_key": "k",
            "base_url": "http://127.0.0.1:1/v1",
            "calibrate_model": "calibrate-model",
            "summary_model": "summary-model",
        },
    }
    if max_concurrency is not None:
        config["capswriter"] = {
            "server_url": "ws://asr.local:6016",
            "max_concurrency": max_concurrency,
        }
    return config


def _run_std(task_id: str, audio: Path, task_dir: Path, tracker: PerfTracker, *, speaker: bool = False):
    info = SimpleNamespace(
        downloaded=True, local_file=str(audio), download_url=None, filename="audio.m4a"
    )
    return _run_standard_download_and_asr(
        task_id=task_id,
        url=f"https://example.com/{task_id}",
        display_url=f"https://example.com/{task_id}",
        parse_url=f"https://example.com/{task_id}",
        download_url=None,
        platform="generic",
        video_id=task_id,
        media_id=task_id,
        video_title="title",
        author="author",
        description="",
        use_speaker_recognition=speaker,
        wechat_webhook=None,
        notification_channel=None,
        notification_webhooks={},
        processing_options={},
        tracker=tracker,
        task_notifier=None,
        is_generic_downloader=False,
        is_from_generic=False,
        has_separate_download_url=False,
        metadata_downloader=None,
        download_downloader=None,
        download_info_obj=info,
        local_media_path=None,
        temp_manager=SimpleNamespace(get_task_dir=lambda _t: str(task_dir)),
        _finalize_presentation_fields=lambda t, a, d: (t, a, d),
        _fail_task_and_notify=lambda msg, **k: {"status": "failed", "message": msg},
        _facade=transcription_facade,
    )


def _run_yt(task_id: str, audio: Path, tracker: PerfTracker):
    yt_cls = type(
        "YoutubeDownloader",
        (),
        {
            "use_api_server": True,
            "fetch_for_transcription": lambda self, u, s: {
                "video_id": task_id,
                "video_title": "yt title",
                "author": "yt author",
                "description": "",
                "platform": "youtube",
                "need_transcription": True,
                "audio_path": str(audio),
            },
        },
    )
    return _run_youtube_api_fast_path(
        task_id=task_id,
        url=f"https://www.youtube.com/watch?v={task_id}",
        display_url=f"https://www.youtube.com/watch?v={task_id}",
        download_url=None,
        metadata_override=None,
        metadata_downloader=yt_cls(),
        has_separate_download_url=False,
        use_speaker_recognition=False,
        processing_options={},
        wechat_webhook=None,
        notification_channel=None,
        notification_webhooks={},
        tracker=tracker,
        task_notifier=None,
        _finalize_presentation_fields=lambda t, a, d: (t, a, d),
        _fail_task_and_notify=lambda msg, **k: {"status": "failed", "message": msg},
        _facade=transcription_facade,
    )


class _ObservableSemaphore:
    """Thin wrapper around BoundedSemaphore to synchronize on real contention."""

    def __init__(self, limit: int, expected_waiters: int):
        self._sem = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self.waiters_blocked = 0
        self.all_waiters_blocked = threading.Event()
        self._expected_waiters = expected_waiters

    def acquire(self, blocking: bool = True, timeout: float | None = None):
        if not blocking or timeout is not None:
            return self._sem.acquire(blocking=blocking, timeout=timeout)
        if self._sem.acquire(blocking=False):
            return True
        with self._lock:
            self.waiters_blocked += 1
            if self.waiters_blocked == self._expected_waiters:
                self.all_waiters_blocked.set()
        return self._sem.acquire(blocking=True)

    def release(self, n: int = 1):
        self._sem.release(n)


def test_shared_capswriter_gate_limits_peak_concurrency_and_tracks_asr_wait(
    tmp_path, monkeypatch
):
    runtime = RuntimeContext(_minimal_config(tmp_path, max_concurrency=2))
    obs_sem = _ObservableSemaphore(limit=2, expected_waiters=2)
    runtime._capswriter_semaphore = obs_sem
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    task_dir = tmp_path / "task_tmp"
    task_dir.mkdir()

    lock = threading.Lock()
    active = 0
    peak = 0
    first_wave_full = threading.Event()
    release_first_wave = threading.Event()
    first_wave_entered = 0

    class _RecordingCache:
        def save_cache(self, **_kwargs):
            return {"files_loc": "loc"}

        def get_task_by_id(self, task_id):
            return {"task_id": task_id, "status": "processing"}

    class _ControlledTranscriber:
        def __init__(self, **_kwargs):
            pass

        def transcribe(self, _path, _base, **_kwargs):
            nonlocal active, peak, first_wave_entered
            with lock:
                active += 1
                peak = max(peak, active)
                first_wave_entered += 1
                is_first_wave = first_wave_entered <= 2
                if first_wave_entered == 2:
                    first_wave_full.set()
            try:
                if is_first_wave:
                    assert first_wave_full.wait(timeout=3.0)
                    assert release_first_wave.wait(timeout=3.0)
                return {"transcript": "ok"}
            finally:
                with lock:
                    active -= 1

    monkeypatch.setattr(transcription_facade, "get_runtime", lambda: runtime)
    monkeypatch.setattr(transcription_facade, "cache_manager", _RecordingCache())
    monkeypatch.setattr(transcription_facade, "_ensure_audio_track", lambda _p: 10.0)
    monkeypatch.setattr(transcription_facade, "_handoff_to_llm_stage", lambda *a, **k: None)
    monkeypatch.setattr(transcription_facade, "Transcriber", _ControlledTranscriber)
    monkeypatch.setattr(
        transcription_facade,
        "get_temp_manager",
        lambda: SimpleNamespace(get_task_dir=lambda _tid: str(task_dir)),
    )
    from video_transcript_api.utils.notifications import slow_alert

    monkeypatch.setattr(slow_alert, "duration_known", lambda *a, **k: None)

    fake_now = {"t": 100.0}
    clock_lock = threading.Lock()

    def fake_monotonic() -> float:
        with clock_lock:
            return fake_now["t"]

    # Patch only perf_tracker.time so Event/Future real timeouts stay intact.
    monkeypatch.setattr(perf_tracker_module, "time", SimpleNamespace(monotonic=fake_monotonic))

    trackers = {name: PerfTracker(task_id=name) for name in ("std-1", "yt-1", "std-2", "yt-2")}

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_run_std, "std-1", audio, task_dir, trackers["std-1"]),
            pool.submit(_run_yt, "yt-1", audio, trackers["yt-1"]),
            pool.submit(_run_std, "std-2", audio, task_dir, trackers["std-2"]),
            pool.submit(_run_yt, "yt-2", audio, trackers["yt-2"]),
        ]
        # Deterministic barriers: 2 tasks hold slots, 2 tasks are blocked in asr_wait.
        assert first_wave_full.wait(timeout=3.0)
        assert obs_sem.all_waiters_blocked.wait(timeout=3.0)
        with lock:
            assert active == 2
            assert peak == 2
        assert obs_sem.waiters_blocked == 2
        assert sum(1 for tracker in trackers.values() if tracker.get_elapsed("asr_wait") is not None) == 2
        with clock_lock:
            fake_now["t"] = 100.05
        release_first_wave.set()
        results = [future.result(timeout=5.0) for future in futures]

    assert all(result["status"] == "success" for result in results)
    assert peak == 2
    assert active == 0
    assert obs_sem.waiters_blocked == 2
    # Wait phase is recorded separately before transcription on every CapsWriter task.
    waits = []
    for name, tracker in trackers.items():
        stages = [record["stage"] for record in tracker._records]
        assert "asr_wait" in stages, f"{name} missing asr_wait: {stages}"
        assert stages.index("asr_wait") < stages.index("transcription")
        waits.append(tracker.get_elapsed("asr_wait"))
    assert sorted(waits) == [0.0, 0.0, 50.0, 50.0]

    # All slots must be released so acquiring max_concurrency succeeds non-blocking.
    assert runtime._capswriter_semaphore.acquire(blocking=False)
    assert runtime._capswriter_semaphore.acquire(blocking=False)
    assert not runtime._capswriter_semaphore.acquire(blocking=False)
    runtime._capswriter_semaphore.release()
    runtime._capswriter_semaphore.release()


def test_capswriter_slot_releases_if_wait_tracking_exit_raises(tmp_path):
    runtime = RuntimeContext(_minimal_config(tmp_path, max_concurrency=1))

    @contextmanager
    def track(stage):
        assert stage == "asr_wait"
        yield
        assert not runtime._capswriter_semaphore.acquire(blocking=False)
        raise RuntimeError("asr wait tracking exit failed")

    with pytest.raises(RuntimeError, match="asr wait tracking exit failed"):
        with runtime.capswriter_slot(SimpleNamespace(track=track)):
            pytest.fail("Transcription must not start after a tracking error")

    assert runtime._capswriter_semaphore.acquire(blocking=False)
    runtime._capswriter_semaphore.release()


def test_capswriter_slot_releases_on_exception_and_save_cache_runs_outside_gate(
    tmp_path, monkeypatch
):
    runtime = RuntimeContext(_minimal_config(tmp_path, max_concurrency=1))
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    task_dir = tmp_path / "task_tmp"
    task_dir.mkdir()

    slot_free_in_save_cache = []

    class _Cache:
        def save_cache(self, **_kwargs):
            acquired = runtime._capswriter_semaphore.acquire(blocking=False)
            slot_free_in_save_cache.append(acquired)
            if acquired:
                runtime._capswriter_semaphore.release()
            return {"files_loc": "loc"}

        def get_task_by_id(self, task_id):
            return {"task_id": task_id, "status": "processing"}

    class _FailingTranscriber:
        def __init__(self, **_kwargs):
            pass

        def transcribe(self, _path, _base, **_kwargs):
            raise RuntimeError("asr boom")

    class _OkTranscriber:
        def __init__(self, **_kwargs):
            pass

        def transcribe(self, _path, _base, **_kwargs):
            return {"transcript": "recovered"}

    monkeypatch.setattr(transcription_facade, "get_runtime", lambda: runtime)
    monkeypatch.setattr(transcription_facade, "cache_manager", _Cache())
    monkeypatch.setattr(transcription_facade, "_ensure_audio_track", lambda _p: 5.0)
    monkeypatch.setattr(transcription_facade, "_handoff_to_llm_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        transcription_facade,
        "get_temp_manager",
        lambda: SimpleNamespace(get_task_dir=lambda _tid: str(task_dir)),
    )
    from video_transcript_api.utils.notifications import slow_alert

    monkeypatch.setattr(slow_alert, "duration_known", lambda *a, **k: None)

    monkeypatch.setattr(transcription_facade, "Transcriber", _FailingTranscriber)
    with pytest.raises(RuntimeError, match="asr boom"):
        _run_std("fail-1", audio, task_dir, PerfTracker(task_id="fail-1"))

    # Slot was released despite the exception, so a subsequent task proceeds.
    monkeypatch.setattr(transcription_facade, "Transcriber", _OkTranscriber)
    result = _run_std("ok-1", audio, task_dir, PerfTracker(task_id="ok-1"))
    assert result["status"] == "success"
    assert slot_free_in_save_cache == [True]


def test_funasr_bypasses_capswriter_concurrency_gate(tmp_path, monkeypatch):
    runtime = RuntimeContext(_minimal_config(tmp_path, max_concurrency=1))
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    task_dir = tmp_path / "task_tmp"
    task_dir.mkdir()

    class _Cache:
        def save_cache(self, **_kwargs):
            return {"files_loc": "loc"}

        def get_task_by_id(self, task_id):
            return {"task_id": task_id, "status": "processing"}

    monkeypatch.setattr(transcription_facade, "get_runtime", lambda: runtime)
    monkeypatch.setattr(transcription_facade, "cache_manager", _Cache())
    monkeypatch.setattr(transcription_facade, "_ensure_audio_track", lambda _p: 5.0)
    monkeypatch.setattr(transcription_facade, "_handoff_to_llm_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        transcription_facade,
        "FunASRSpeakerClient",
        lambda: SimpleNamespace(
            transcribe_sync=lambda _p: {
                "formatted_text": "spk text",
                "transcription_result": {"segments": [{"text": "spk text", "speaker": "0"}]},
            }
        ),
    )
    from video_transcript_api.utils.notifications import slow_alert

    monkeypatch.setattr(slow_alert, "duration_known", lambda *a, **k: None)

    # Hold the only CapsWriter slot before invoking FunASR.
    assert runtime._capswriter_semaphore.acquire(blocking=False)
    try:
        tracker = PerfTracker(task_id="funasr-1")
        result = _run_std("funasr-1", audio, task_dir, tracker, speaker=True)
        assert result["status"] == "success"
        assert tracker.get_elapsed("asr_wait") is None
    finally:
        runtime._capswriter_semaphore.release()
