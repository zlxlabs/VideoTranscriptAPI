"""Output names and task-dir isolation for CapsWriter non-upload workspaces."""

from types import SimpleNamespace

import pytest
from capswriter_asr import Transcript
from loguru import logger as loguru_logger

import video_transcript_api.api.services.transcription as transcription
from tests.unit.test_media_duration_probe import _run as run_generic
from tests.unit.test_transcription_audio_admission import (
    FakeCacheManager,
    FakeQueue,
    RecordingRouter,
    RecordingTranscriber,
    make_youtube_api_downloader,
    wired,
)
from tests.unit.test_youtube_api_duration import _run as run_youtube_api
from video_transcript_api.downloaders.generic import GenericDownloader
from video_transcript_api.downloaders.models import DownloadInfo, VideoMetadata
from video_transcript_api.transcriber import capswriter_client as cc
from video_transcript_api.transcriber import transcriber as transcriber_module
from video_transcript_api.utils import url_validator
from video_transcript_api.utils.tempfile_manager import TempFileManager


def test_youtube_api_output_base_contains_task_id(wired, monkeypatch, tmp_path):
    task_id = "task-youtube-output"
    result, _rec, _runner = run_youtube_api(
        wired, monkeypatch, tmp_path, task_id=task_id
    )

    assert result["status"] == "success", result
    assert len(RecordingTranscriber.calls) == 1
    output_base = RecordingTranscriber.calls[0][1]
    assert output_base.endswith(f"-{task_id}"), output_base


def test_generic_output_base_contains_task_id(wired, monkeypatch, tmp_path):
    task_id = "task-generic-output"
    result, _downloader, _runner = run_generic(
        wired, monkeypatch, tmp_path, task_id=task_id
    )

    assert result["status"] == "success", result
    assert len(RecordingTranscriber.calls) == 1
    output_base = RecordingTranscriber.calls[0][1]
    assert output_base.endswith(f"-{task_id}"), output_base


def _setup_real_capswriter_harness(tmp_path, monkeypatch, *, outcome):
    workspace = tmp_path / "shared_workspace"
    tm = TempFileManager(str(tmp_path / "temp"), retention_hours=24)
    cache = FakeCacheManager()
    router = RecordingRouter()
    observed_artifacts = []

    if outcome == "cache_failure":
        monkeypatch.setattr(cache, "save_cache", lambda **_kw: False)

    llm_queue = FakeQueue()
    if outcome == "llm_failure":
        def _fail_put(_item):
            raise RuntimeError("simulated llm queue failure")

        llm_queue.put = _fail_put

    monkeypatch.setattr(transcriber_module, "get_workspace_dir", lambda: str(workspace))
    monkeypatch.setattr(cc, "load_config", lambda: {"storage": {}, "capswriter": {}})
    monkeypatch.setattr(cc.Config, "generate_funasr_compat", True)

    def _fake_sdk(_file_path, *_args, **_kwargs):
        return Transcript(
            text="isolated body",
            tokens=["isolated", " ", "body"],
            timestamps=[0.0, 0.2, 0.5],
            duration=1.0,
            raw={
                "text_accu": "isolated body",
                "tokens": ["isolated", " ", "body"],
                "timestamps": [0.0, 0.2, 0.5],
                "task_id": "cw-423",
            },
        )

    monkeypatch.setattr(cc, "transcribe_file_sync", _fake_sdk)

    def _build_transcriber(*args, **kwargs):
        instance = transcriber_module.Transcriber(
            config={"capswriter": {"server_url": "ws://127.0.0.1:6006"}, "storage": {}},
            *args,
            **kwargs,
        )
        orig_transcribe = instance.transcribe

        def _spied_transcribe(audio_path, output_base=None, media_duration=None):
            res = orig_transcribe(audio_path, output_base=output_base, media_duration=media_duration)
            observed_artifacts.extend(str(p) for p in res.get("generated_files", []))
            return res

        instance.transcribe = _spied_transcribe
        return instance

    monkeypatch.setattr(transcription, "get_temp_manager", lambda: tm)
    monkeypatch.setattr(transcription, "cache_manager", cache)
    monkeypatch.setattr(transcription, "get_notification_router", lambda: router)
    monkeypatch.setattr(transcription, "llm_task_queue", llm_queue)
    monkeypatch.setattr(transcription, "Transcriber", _build_transcriber)
    monkeypatch.setattr(transcription, "_ensure_audio_track", lambda _p: 5.0)
    monkeypatch.setattr(url_validator, "validate_url_safe", lambda u: u)
    monkeypatch.setattr(transcription.slow_alert, "track_transcription", lambda *_a, **_k: None)
    monkeypatch.setattr(transcription.slow_alert, "duration_known", lambda *_a, **_k: None)
    monkeypatch.setattr(transcription.slow_alert, "cancel_all", lambda *_a, **_k: None)

    return workspace, tm, cache, observed_artifacts


@pytest.mark.parametrize("route", ["standard", "download_url", "youtube_fast_path"])
@pytest.mark.parametrize("outcome", ["success", "cache_failure", "llm_failure"])
def test_non_upload_capswriter_paths_isolate_artifacts_to_task_dir(
    tmp_path, monkeypatch, route, outcome
):
    """#423: standard, download_url, and youtube fast path write txt/JSON to task_dir, not workspace."""
    workspace, tm, cache, observed_artifacts = _setup_real_capswriter_harness(
        tmp_path, monkeypatch, outcome=outcome
    )
    sample = tmp_path / "media.m4a"
    sample.write_bytes(b"fake audio")
    task_id = f"t-423-{route}-{outcome}"
    url = "https://www.youtube.com/watch?v=vid423" if route == "youtube_fast_path" else "https://example.invalid/clip"
    cache.tasks[task_id] = {
        "task_id": task_id,
        "url": url,
        "status": "queued",
        "notify_targets": {"wechat": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k423"},
    }

    if route == "youtube_fast_path":
        dl, _rec = make_youtube_api_downloader(tm, sample, filename="fast.m4a")
        monkeypatch.setattr(transcription, "create_downloader", lambda _u: dl)
        download_url = None
    elif route == "download_url":
        class _MetaDl:
            use_api_server = False
            def get_metadata(self, _u):
                return VideoMetadata(video_id="v423", platform="generic", title="t", author="a", description="")
        monkeypatch.setattr(transcription, "create_downloader", lambda _u: _MetaDl())
        def _fake_generic_download(self, _u, filename):
            target = tm.get_current_task_dir() / filename
            target.write_bytes(sample.read_bytes())
            return str(target)
        monkeypatch.setattr(GenericDownloader, "download_file", _fake_generic_download)
        download_url = "https://cdn.example.invalid/media.m4a"
    else:
        class _StdDl:
            use_api_server = False
            def get_metadata(self, _u):
                return VideoMetadata(video_id="v423", platform="generic", title="t", author="a", description="")
            def get_subtitle(self, _u):
                return None
            def get_download_info(self, _u):
                return DownloadInfo(download_url="https://cdn.example.invalid/s.m4a", file_ext="m4a", filename="s.m4a", downloaded=False)
            def download_file(self, _u, filename):
                target = tm.get_current_task_dir() / filename
                target.write_bytes(sample.read_bytes())
                return str(target)
        monkeypatch.setattr(transcription, "create_downloader", lambda _u: _StdDl())
        download_url = None

    result = transcription.process_transcription(
        task_id=task_id,
        url=url,
        use_speaker_recognition=False,
        download_url=download_url,
    )

    assert result["status"] == ("success" if outcome == "success" else "failed"), result
    expected_task_dir = str(tm.base_dir / f"task_{task_id}")
    assert len(observed_artifacts) == 2, observed_artifacts
    assert any(p.endswith(".txt") for p in observed_artifacts)
    assert any(p.endswith("_funasr.json") for p in observed_artifacts)
    for artifact_path in observed_artifacts:
        assert artifact_path.startswith(expected_task_dir), (
            f"CapsWriter artifact {artifact_path!r} escaped task dir {expected_task_dir!r}"
        )

    workspace_files = [p for p in workspace.rglob("*") if p.is_file()] if workspace.exists() else []
    assert workspace_files == [], f"Shared workspace has leaked artifacts: {workspace_files}"
    assert tm.get_task_dir(task_id) is None
    assert not (tm.base_dir / f"task_{task_id}").exists()


def test_missing_task_dir_fails_fast_with_visibility_code(tmp_path, monkeypatch):
    """#423: missing task_dir logs capswriter-task-dir-missing and fails without touching workspace."""
    from video_transcript_api.api.services.transcription_asr_runner import (
        _run_standard_download_and_asr,
    )
    from video_transcript_api.api.services.transcription_youtube_fast_path import (
        _run_youtube_api_fast_path,
    )

    workspace = tmp_path / "shared_workspace"
    monkeypatch.setattr(transcriber_module, "get_workspace_dir", lambda: str(workspace))

    class _MissingDirTM:
        def get_task_dir(self, _task_id):
            return None

    missing_tm = _MissingDirTM()
    transcriber_calls = []
    monkeypatch.setattr(transcription, "get_temp_manager", lambda: missing_tm)
    monkeypatch.setattr(transcription, "cache_manager", FakeCacheManager())
    monkeypatch.setattr(transcription, "llm_task_queue", FakeQueue())
    monkeypatch.setattr(transcription, "_ensure_audio_track", lambda _p: 5.0)
    monkeypatch.setattr(
        transcription,
        "Transcriber",
        lambda *a, **k: transcriber_calls.append((a, k)) or SimpleNamespace(transcribe=lambda *x, **y: {"transcript": "x"}),
    )

    from contextlib import nullcontext

    sample = tmp_path / "sample.m4a"
    sample.write_bytes(b"audio")
    tracker = SimpleNamespace(
        track=lambda _name: nullcontext(),
        set_media_duration=lambda _d: None,
        observation=lambda: {},
    )
    failures = []

    class _StdDl:
        use_api_server = False
        def get_download_info(self, _u):
            return DownloadInfo(download_url=None, file_ext="m4a", filename="sample.m4a", downloaded=True, local_file=str(sample))
        def download_file(self, _u, _f):
            return str(sample)

    records = []
    sink_id = loguru_logger.add(lambda m: records.append((m.record["level"].name, str(m))), level="WARNING")
    try:
        with pytest.raises(RuntimeError, match="capswriter-task-dir-missing"):
            _run_standard_download_and_asr(
                task_id="t-missing-std",
                url="https://example.invalid/v",
                display_url="https://example.invalid/v",
                parse_url="https://example.invalid/v",
                download_url=None,
                platform="generic",
                video_id="v1",
                media_id="v1",
                video_title="t",
                author="a",
                description="",
                use_speaker_recognition=False,
                wechat_webhook=None,
                notification_channel=None,
                notification_webhooks={},
                processing_options={},
                tracker=tracker,
                task_notifier=SimpleNamespace(),
                is_generic_downloader=True,
                is_from_generic=True,
                has_separate_download_url=False,
                metadata_downloader=None,
                download_downloader=_StdDl(),
                download_info_obj=None,
                local_media_path=None,
                temp_manager=missing_tm,
                _finalize_presentation_fields=lambda t, a, d: (t, a, d),
                _fail_task_and_notify=lambda msg, **_k: {"status": "failed", "message": msg},
            )

        yt_dl, _rec = make_youtube_api_downloader(
            TempFileManager(str(tmp_path / "yt_tmp")), sample, filename="yt.m4a"
        )
        yt_result = _run_youtube_api_fast_path(
            task_id="t-missing-yt",
            url="https://www.youtube.com/watch?v=v1",
            display_url="https://www.youtube.com/watch?v=v1",
            download_url=None,
            metadata_override=None,
            metadata_downloader=yt_dl,
            has_separate_download_url=False,
            use_speaker_recognition=False,
            processing_options={},
            wechat_webhook=None,
            notification_channel=None,
            notification_webhooks={},
            tracker=tracker,
            task_notifier=SimpleNamespace(),
            _finalize_presentation_fields=lambda t, a, d: (t, a, d),
            _fail_task_and_notify=lambda msg, **_k: failures.append(msg) or {"status": "failed", "message": msg},
        )
    finally:
        loguru_logger.remove(sink_id)

    assert yt_result["status"] == "failed"
    assert "capswriter-task-dir-missing" in yt_result["message"]
    assert transcriber_calls == []
    warning_lines = [msg for lvl, msg in records if lvl == "WARNING" and "capswriter-task-dir-missing" in msg]
    assert len(warning_lines) >= 2, records
    assert not workspace.exists() or list(workspace.rglob("*")) == []

