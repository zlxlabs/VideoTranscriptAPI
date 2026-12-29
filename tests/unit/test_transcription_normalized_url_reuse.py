"""Ensure process_transcription reuses the URLParser-normalized URL downstream."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger as loguru_logger

import video_transcript_api.api.services.transcription as svc
from video_transcript_api.api.context import RuntimeContext, bind_runtime, unbind_runtime
from video_transcript_api.api.routes import tasks as tasks_routes
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.utils import busy_lock
from video_transcript_api.utils.logging.audit_logger import AuditLogger
from video_transcript_api.utils.url_parser import ParsedURL


SHORT_URL = "https://b23.tv/short-code"
NORMALIZED_URL = "https://www.bilibili.com/video/BV1AoEg6SEW4?p=2"


class _RecordingDownloader:
    """Minimal downloader that records URLs passed through the cache-miss flow."""

    def __init__(self):
        self.metadata_urls = []
        self.download_info_urls = []

    def get_metadata(self, url):
        self.metadata_urls.append(url)
        return SimpleNamespace(
            video_id="BV1AoEg6SEW4",
            title="Test video",
            author="Test author",
            description="Test description",
            platform="bilibili",
        )

    def get_download_info(self, url):
        self.download_info_urls.append(url)
        return None


def test_bilibili_normalized_url_is_reused_for_metadata_and_download_info(monkeypatch, bound_test_runtime):
    """A b23 URL resolved once by URLParser must not reach downstream downloaders."""
    fake_cache = MagicMock()
    fake_cache.get_cache_strict.return_value = None
    monkeypatch.setattr(svc, "cache_manager", fake_cache)
    monkeypatch.setattr(svc, "get_notification_router", lambda: MagicMock())

    parsed_url = ParsedURL(
        platform="bilibili",
        video_id="BV1AoEg6SEW4",
        normalized_url=NORMALIZED_URL,
        is_short_url=True,
        original_url=SHORT_URL,
    )
    monkeypatch.setattr(
        "video_transcript_api.utils.url_parser.URLParser.parse",
        lambda _self, url: parsed_url,
    )

    downloader = _RecordingDownloader()
    factory_urls = []

    def create_recording_downloader(url):
        factory_urls.append(url)
        return downloader

    monkeypatch.setattr(svc, "create_downloader", create_recording_downloader)

    result = svc.process_transcription(task_id="normalized-url", url=SHORT_URL)

    assert result["status"] == "failed"
    assert factory_urls == [NORMALIZED_URL]
    assert downloader.metadata_urls == [NORMALIZED_URL]
    assert downloader.download_info_urls == [NORMALIZED_URL]


def test_preparsed_bilibili_url_skips_parser_and_preserves_original_notification(monkeypatch, bound_test_runtime):
    """The API-resolved canonical URL is authoritative for worker processing."""
    fake_cache = MagicMock()
    fake_cache.get_cache_strict.return_value = None
    monkeypatch.setattr(svc, "cache_manager", fake_cache)

    notification_router = MagicMock()
    monkeypatch.setattr(svc, "get_notification_router", lambda: notification_router)
    monkeypatch.setattr(
        "video_transcript_api.utils.url_parser.URLParser.parse",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("worker must not parse an API-preparsed URL")
        ),
    )

    downloader = _RecordingDownloader()
    factory_urls = []

    def create_recording_downloader(url):
        factory_urls.append(url)
        return downloader

    monkeypatch.setattr(svc, "create_downloader", create_recording_downloader)

    parsed_url = ParsedURL(
        platform="bilibili",
        video_id="BV1AoEg6SEW4",
        normalized_url=NORMALIZED_URL,
        is_short_url=True,
        original_url=SHORT_URL,
    )

    result = svc.process_transcription(
        task_id="api-preparsed-url",
        url=SHORT_URL,
        preparsed_url=parsed_url,
        url_parse_attempted=True,
    )

    assert result["status"] == "failed"
    fake_cache.get_cache_strict.assert_called_once_with(
        platform="bilibili",
        media_id="BV1AoEg6SEW4",
        use_speaker_recognition=False,
        exact_variant=True,
        include_optional_card=False,
    )
    assert factory_urls == [NORMALIZED_URL]
    assert downloader.metadata_urls == [NORMALIZED_URL]
    assert downloader.download_info_urls == [NORMALIZED_URL]
    assert notification_router.notify_task_status.call_args.kwargs["url"] == SHORT_URL


def test_process_transcription_isolates_native_and_download_urls_without_log_leak(
    tmp_path, monkeypatch, bound_test_runtime
):
    """Native and separate download_url runs stay isolated across cache, tasks, and logs."""
    cache = CacheManager(cache_dir=str(tmp_path / "cache"))
    llm_queue = MagicMock()
    notifier = MagicMock()
    monkeypatch.setattr(svc, "cache_manager", cache)
    monkeypatch.setattr(svc, "llm_task_queue", llm_queue)
    monkeypatch.setattr(svc, "get_notification_router", lambda: notifier)
    monkeypatch.setattr(svc, "get_inflight_registry", lambda: MagicMock())
    monkeypatch.setattr(svc, "_ensure_audio_track", lambda _path: 12.0)

    from video_transcript_api.utils import url_validator
    from video_transcript_api.downloaders import generic as generic_mod

    monkeypatch.setattr(url_validator, "validate_url_safe", lambda value: value)

    url = "https://www.youtube.com/watch?v=vid_tx_ns"
    alias_url = "https://youtu.be/vid_tx_ns"
    secret_a = "secret_tx_token_alpha"
    secret_b = "secret_tx_token_beta"
    dl_a = f"https://cdn.example.com/streams/alpha.mp3?token={secret_a}"
    dl_b = f"https://cdn.example.com/streams/beta.mp3?token={secret_b}"
    parsed = ParsedURL(
        platform="youtube",
        video_id="vid_tx_ns",
        normalized_url=url,
        is_short_url=False,
        original_url=url,
    )

    class YoutubeDownloader:
        use_api_server = False

        def get_metadata(self, _u):
            return SimpleNamespace(
                video_id="vid_tx_ns",
                title="Native Video Title",
                author="Native Author",
                description="",
                platform="youtube",
            )

        def get_subtitle_result(self, _u):
            return SimpleNamespace(text="native subtitle transcript", segments=[])

    monkeypatch.setattr(svc, "create_downloader", lambda _u: YoutubeDownloader())

    downloaded_sources = []

    class _FakeGenericDownloader:
        def download_file(self, actual_url, filename):
            downloaded_sources.append(actual_url)
            out = tmp_path / f"{len(downloaded_sources)}_{filename}"
            out.write_bytes(actual_url.encode("utf-8"))
            return str(out)

    monkeypatch.setattr(generic_mod, "GenericDownloader", _FakeGenericDownloader)

    class _FakeTranscriber:
        def __init__(self, output_dir=None):
            self.output_dir = output_dir

        def transcribe(self, local_file, _output_base, **_kwargs):
            raw = open(local_file, "rb").read().decode("utf-8")
            label = "transcript from dl A" if "alpha.mp3" in raw else "transcript from dl B"
            return {"transcript": label}

    class _FakeFunASR:
        def transcribe_sync(self, _local_file):
            return {
                "formatted_text": "Speaker0: dl A speaker text",
                "transcription_result": {
                    "segments": [{"speaker": "Speaker0", "text": "dl A speaker text"}]
                },
            }

        def format_transcript_with_speakers(self, data):
            return "\n".join(seg["text"] for seg in data.get("segments", []))

    monkeypatch.setattr(svc, "Transcriber", _FakeTranscriber)
    monkeypatch.setattr(svc, "FunASRSpeakerClient", _FakeFunASR)

    messages = []
    sink_id = loguru_logger.add(lambda msg: messages.append(str(msg)), level="DEBUG")
    try:
        t_dl_a = cache.create_task(
            url=url, platform="youtube", media_id="vid_tx_ns", download_url=dl_a
        )
        res_dl_a = svc.process_transcription(
            task_id=t_dl_a["task_id"],
            url=url,
            download_url=dl_a,
            preparsed_url=parsed,
            url_parse_attempted=True,
        )
        assert res_dl_a["status"] == "success"
        dl_a_payload = llm_queue.put.call_args_list[-1].args[0]
        assert dl_a_payload["platform"] == "download_source"
        assert dl_a_payload["media_id"].startswith("dl_")
        assert secret_a not in dl_a_payload["expected_files_loc"]
        assert dl_a_payload["display_url"] == url

        t_native = cache.create_task(
            url=alias_url, platform="youtube", media_id="vid_tx_ns"
        )
        res_native = svc.process_transcription(
            task_id=t_native["task_id"],
            url=alias_url,
            download_url=None,
            preparsed_url=parsed,
            url_parse_attempted=True,
        )
        assert res_native["status"] == "success"
        native_payload = llm_queue.put.call_args_list[-1].args[0]
        assert native_payload["platform"] == "youtube"
        assert native_payload["media_id"] == "vid_tx_ns"
        assert native_payload["transcript"] == "native subtitle transcript"

        t_dl_b = cache.create_task(
            url=url, platform="youtube", media_id="vid_tx_ns", download_url=dl_b
        )
        res_dl_b = svc.process_transcription(
            task_id=t_dl_b["task_id"],
            url=url,
            download_url=dl_b,
            preparsed_url=parsed,
            url_parse_attempted=True,
        )
        assert res_dl_b["status"] == "success"
        dl_b_payload = llm_queue.put.call_args_list[-1].args[0]
        assert dl_b_payload["platform"] == "download_source"
        assert dl_b_payload["media_id"] != dl_a_payload["media_id"]
        assert dl_b_payload["transcript"] == "transcript from dl B"
        assert secret_b not in dl_b_payload["expected_files_loc"]

        # Repeat same download_url_a: must hit cache without re-downloading.
        downloads_before_repeat = len(downloaded_sources)
        t_dl_a_repeat = cache.create_task(
            url=url, platform="youtube", media_id="vid_tx_ns", download_url=dl_a
        )
        res_dl_a_repeat = svc.process_transcription(
            task_id=t_dl_a_repeat["task_id"],
            url=url,
            download_url=dl_a,
            preparsed_url=parsed,
            url_parse_attempted=True,
        )
        assert res_dl_a_repeat["status"] == "success"
        assert res_dl_a_repeat["data"]["cached"] is True
        assert res_dl_a_repeat["data"]["transcript"] == "transcript from dl A"
        assert len(downloaded_sources) == downloads_before_repeat

        # Speaker variant for download_url_a must miss plain cache and run FunASR.
        t_dl_a_spk = cache.create_task(
            url=url,
            platform="youtube",
            media_id="vid_tx_ns",
            download_url=dl_a,
            use_speaker_recognition=True,
        )
        res_dl_a_spk = svc.process_transcription(
            task_id=t_dl_a_spk["task_id"],
            url=url,
            download_url=dl_a,
            use_speaker_recognition=True,
            preparsed_url=parsed,
            url_parse_attempted=True,
        )
        assert res_dl_a_spk["status"] == "success"
        assert len(downloaded_sources) == downloads_before_repeat + 1
        spk_payload = llm_queue.put.call_args_list[-1].args[0]
        assert spk_payload["platform"] == "download_source"
        assert spk_payload["media_id"] == dl_a_payload["media_id"]
        assert spk_payload["use_speaker_recognition"] is True
    finally:
        loguru_logger.remove(sink_id)
        cache.close()

    assert all(secret_a not in msg for msg in messages)
    assert all(secret_b not in msg for msg in messages)
    assert all("cdn.example.com/streams/alpha.mp3" not in msg for msg in messages)
    assert all("cdn.example.com/streams/beta.mp3" not in msg for msg in messages)


def test_transcribe_route_isolates_download_source_and_redacts_logs(tmp_path, monkeypatch):
    """POST /api/transcribe resolves storage identity once and never logs raw download_url."""
    lock_path = tmp_path / "busy.lock"
    lock_path.touch()
    busy_lock.reset_busy_lock_for_testing()
    busy_lock.configure_busy_lock(str(lock_path))

    runtime = RuntimeContext(
        {
            "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "tok"},
            "concurrent": {"max_workers": 1, "queue_size": 10, "llm_max_workers": 1},
            "storage": {
                "cache_dir": str(tmp_path / "cache"),
                "workspace_dir": str(tmp_path / "workspace"),
                "temp_dir": str(tmp_path / "temp"),
                "audit_db": str(tmp_path / "audit.db"),
            },
            "web": {"base_url": "http://localhost:8000"},
            "llm": {
                "api_key": "test-key",
                "base_url": "http://127.0.0.1:1/v1",
                "calibrate_model": "cal",
                "summary_model": "sum",
            },
            "log": {"file": str(tmp_path / "app.log")},
        }
    )
    runtime.start()
    runtime.audit_logger.close()
    runtime.audit_logger = AuditLogger(str(tmp_path / "audit.db"))
    runtime.cache_manager.audit_logger = runtime.audit_logger

    app = FastAPI()
    app.state.runtime = runtime
    app.include_router(tasks_routes.router)
    app.dependency_overrides[svc.verify_token] = lambda: {
        "user_id": "tester",
        "api_key": "test-api-key",
    }

    @app.middleware("http")
    async def bind_test_runtime(request, call_next):
        token = bind_runtime(runtime)
        try:
            return await call_next(request)
        finally:
            unbind_runtime(token)

    monkeypatch.setattr(tasks_routes, "get_notification_router", lambda: MagicMock())

    url = "https://www.youtube.com/watch?v=route_vid_1"
    alias_url = "https://youtu.be/route_vid_1"
    secret = "route_secret_tok_555"
    dl_a = f"https://cdn.example.com/route/a.mp4?token={secret}"
    dl_b = "https://cdn.example.com/route/b.mp4?token=route_secret_tok_666"

    monkeypatch.setattr(
        "video_transcript_api.utils.url_parser.URLParser.parse",
        lambda _self, raw_url: ParsedURL(
            platform="youtube",
            video_id="route_vid_1",
            normalized_url=url,
            is_short_url=(raw_url == alias_url),
            original_url=raw_url,
        ),
    )

    messages = []
    sink_id = loguru_logger.add(lambda msg: messages.append(str(msg)), level="DEBUG")
    try:
        with TestClient(app) as client:
            r_dl_a = client.post(
                "/api/transcribe", json={"url": url, "download_url": dl_a}
            )
            r_native = client.post("/api/transcribe", json={"url": url})
            r_native_alias = client.post("/api/transcribe", json={"url": alias_url})
            r_dl_b = client.post(
                "/api/transcribe", json={"url": url, "download_url": dl_b}
            )
            r_dl_a_again = client.post(
                "/api/transcribe", json={"url": url, "download_url": dl_a}
            )
    finally:
        loguru_logger.remove(sink_id)

    try:
        assert r_dl_a.status_code == 200
        assert r_native.status_code == 200
        assert r_native_alias.status_code == 200
        assert r_dl_b.status_code == 200
        assert r_dl_a_again.status_code == 200

        dl_a_data = r_dl_a.json()["data"]
        native_data = r_native.json()["data"]
        native_alias_data = r_native_alias.json()["data"]
        dl_b_data = r_dl_b.json()["data"]
        dl_a_again_data = r_dl_a_again.json()["data"]

        assert dl_a_data["view_token"] != native_data["view_token"]
        assert native_alias_data["view_token"] == native_data["view_token"]
        assert dl_b_data["view_token"] != dl_a_data["view_token"]
        assert dl_b_data["view_token"] != native_data["view_token"]
        assert dl_a_again_data["view_token"] == dl_a_data["view_token"]

        row_dl_a = runtime.cache_manager.get_task_by_id(dl_a_data["task_id"])
        row_native = runtime.cache_manager.get_task_by_id(native_data["task_id"])
        assert row_dl_a["platform"] == "download_source"
        assert row_dl_a["media_id"].startswith("dl_")
        assert row_native["platform"] == "youtube"
        assert row_native["media_id"] == "route_vid_1"
        assert all(secret not in msg for msg in messages)
        assert all("cdn.example.com/route/a.mp4" not in msg for msg in messages)
    finally:
        runtime.close()
