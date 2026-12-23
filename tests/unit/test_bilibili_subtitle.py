"""Bilibili WBI subtitle selection, security, quality and refresh tests.

No test performs real network I/O. Console output is ASCII-only English.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from loguru import logger as loguru_logger

import video_transcript_api.api.services.transcription as transcription_service
from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.models import DownloadInfo, VideoMetadata
from video_transcript_api.downloaders.subtitle_types import SubtitleResult
from video_transcript_api.downloaders.bilibili_subtitle import (
    BilibiliSubtitleClient,
    select_subtitle_track,
    signed_wbi_params,
    subtitle_quality_rejection,
    validated_subtitle_url,
)
from video_transcript_api.llm.segmenters.text_segmenter import TextSegmenter


BV_ID = "BV1AoEg6SEW4"
URL = f"https://www.bilibili.com/video/{BV_ID}?p=2"
METADATA = {
    "aid": 1234,
    "title": "中文视频标题",
    "duration": 9999,
    "pages": [
        {"page": 1, "cid": 11, "duration": 30},
        {"page": 2, "cid": 22, "duration": 120},
    ],
}


def _cues(duration=120, count=10):
    step = (duration - 10) / count
    return [
        {
            "start_time": index * step,
            "end_time": (index + 1) * step,
            "text": f"这是第{index}句用于验证字幕质量且内容各不相同的中文句子",
        }
        for index in range(count)
    ]


def _api_response(payload):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


def _nav_response():
    return _api_response({
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
            }
        },
    })


def _player_response(*, code=0, expired=False):
    if code != 0:
        return _api_response({"code": code, "data": {}})
    return _api_response({
        "code": 0,
        "data": {
            "login_mid": 0 if expired else 123,
            "need_login_subtitle": expired,
            "subtitle": {
                "need_login_subtitle": expired,
                "subtitles": [] if expired else [
                    {
                        "lan": "ai-en",
                        "type": 1,
                        "subtitle_url": "//aisubtitle.hdslb.com/english.json",
                    },
                    {
                        "lan": "ai-zh",
                        "type": 1,
                        "ai_type": 1,
                        "subtitle_url": "//aisubtitle.hdslb.com/chinese.json",
                    },
                ],
            },
        },
    })


def _cdn_response(cues=None, headers=None):
    response = Mock()
    response.status_code = 200
    response.headers = headers or {}
    response.raise_for_status.return_value = None
    source_cues = cues if cues is not None else _cues()
    body = [
        {
            "from": cue["start_time"],
            "to": cue["end_time"],
            "content": cue["text"],
        }
        for cue in source_cues
    ]
    response.iter_content.return_value = iter([json.dumps({"body": body}).encode()])
    response.close = Mock()
    return response


def _client(config=None):
    return BilibiliSubtitleClient(
        config or {"subtitle_enabled": True},
        Mock(return_value=METADATA),
        "anonymous-buvid3",
    )


def test_wbi_signature_matches_fixed_standard_vector():
    signed = signed_wbi_params(
        {"aid": 123, "bvid": "BV1test", "cid": 456},
        "a" * 32,
        "b" * 32,
        wts=1700000000,
    )
    assert signed["w_rid"] == "2d6d8b6347cd8c6cb5cab7b466b48655"  # pragma: allowlist secret
    assert signed["wts"] == "1700000000"


def test_track_selection_prioritizes_human_cc_and_matching_language():
    tracks = [
        {"lan": "ai-zh", "type": 1, "subtitle_url": "//a.hdslb.com/ai"},
        {"lan": "zh-CN", "type": 0, "ai_type": 0, "subtitle_url": "//a.hdslb.com/cc"},
        {"lan": "en", "type": 0, "ai_type": 0, "subtitle_url": "//a.hdslb.com/en"},
    ]
    assert select_subtitle_track(tracks, "中文标题")["lan"] == "zh-CN"
    assert select_subtitle_track(tracks[2:], "中文标题") is None
    assert select_subtitle_track(tracks[:2], "English title")["lan"] == "zh-CN"
    assert select_subtitle_track(tracks, "English title")["lan"] == "en"


def test_non_cjk_title_prefers_english_within_same_cc_ai_class():
    tracks = [
        {"lan": "ai-zh", "type": 1, "subtitle_url": "//a.hdslb.com/zh"},
        {"lan": "ai-en", "type": 1, "subtitle_url": "//a.hdslb.com/en"},
    ]
    assert select_subtitle_track(tracks, "English title")["lan"] == "ai-en"


@pytest.mark.parametrize(
    "url",
    [
        "http://aisubtitle.hdslb.com/a.json",
        "https://hdslb.com.evil.invalid/a.json",
        "https://evilinvalid/a.json",
        "https://user:pass@aisubtitle.hdslb.com/a.json",  # pragma: allowlist secret
        "file:///tmp/subtitle.json",
    ],
)
def test_subtitle_url_rejects_unsafe_destinations(url):
    assert validated_subtitle_url(url) is None


def test_subtitle_url_accepts_protocol_relative_official_cdn():
    assert validated_subtitle_url("//aisubtitle.hdslb.com/a.json") == (
        "https://aisubtitle.hdslb.com/a.json"
    )


@pytest.mark.parametrize(
    ("cues", "duration", "language", "reason"),
    [
        ([{"start_time": 0, "end_time": 2, "text": "♪ [Music] ..."}], 30, "zh", "M1_empty"),
        ([{"start_time": 0, "end_time": 20, "text": "很少"}], 120, "zh-CN", "M2_cjk_density"),
        ([{"start_time": 0, "end_time": 20, "text": "too few words"}], 120, "en", "M2_word_density"),
    ],
)
def test_quality_m1_and_m2_rejections(cues, duration, language, reason):
    assert subtitle_quality_rejection(cues, duration, language) == reason


def test_quality_m3_rejects_truncated_and_out_of_bounds_timelines():
    truncated = _cues(duration=120, count=20)
    assert subtitle_quality_rejection(truncated, 600, "zh") == "M3_truncated"
    out_of_bounds = _cues(duration=700, count=20)
    assert subtitle_quality_rejection(out_of_bounds, 600, "zh") == "M3_out_of_bounds"


def test_quality_m4_rejects_repeated_hallucination_over_half():
    cues = _cues(duration=30, count=10)
    for index in range(6):
        cues[index]["text"] = "同一句幻觉"
    assert subtitle_quality_rejection(cues, 30, "zh") == "M4_repetition"
    cues[0]["text"] = "不再重复的第一句"
    assert subtitle_quality_rejection(cues, 30, "zh") is None


def test_multi_page_fetch_uses_selected_cid_duration_and_minimum_cookie():
    client = _client({
        "subtitle_enabled": True,
        "bilibili_cookie": "SESSDATA=session-value; other=must-not-leak",
    })
    with patch(
        "video_transcript_api.downloaders.bilibili_subtitle.requests.get",
        side_effect=[_nav_response(), _player_response()],
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
        return_value=_cdn_response(),
    ) as cdn:
        result = client.get_subtitle_result(URL)

    assert result is not None
    player_call = get.call_args_list[1]
    assert player_call.args == ("https://api.bilibili.com/x/player/wbi/v2",)
    assert player_call.kwargs["params"]["cid"] == "22"
    assert player_call.kwargs["params"]["aid"] == "1234"
    for api_call in get.call_args_list:
        assert api_call.kwargs["headers"]["Cookie"] == "SESSDATA=session-value"
        assert "must-not-leak" not in str(api_call.kwargs["headers"])
    assert "Cookie" not in cdn.call_args.kwargs["headers"]
    assert cdn.call_args.kwargs["allow_redirects"] is False
    assert result.text == "\n".join(cue["text"] for cue in _cues())
    assert result.segments == _cues()
    assert result.metadata == {
        "source": "bilibili_wbi",
        "subtitle_lan": "ai-zh",
        "subtitle_is_ai": True,
    }


def test_quality_rejection_returns_none_and_emits_locked_log_code():
    client = _client()
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_subtitle.requests.get",
            side_effect=[_nav_response(), _player_response()],
        ), patch(
            "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
            return_value=_cdn_response(
                cues=[{"start_time": 0, "end_time": 1, "text": "太少"}]
            ),
        ):
            assert client.get_subtitle_result(URL) is None
    finally:
        loguru_logger.remove(sink)
    assert any("bilibili-subtitle-rejected" in line for line in lines)


def test_expired_sessdata_forces_one_refresh_and_retries_without_leaking_cookie():
    client = _client({
        "subtitle_enabled": True,
        "cookiecloud": {
            "enabled": True,
            "url": "https://cookiecloud.example/get/uuid",
            "uuid": "uuid",
            "password": "secret",  # pragma: allowlist secret -- dummy fixture
            "ttl_seconds": 60,
        },
    })
    cookiecloud = Mock()
    cookiecloud.get_sessdata.side_effect = ["stale-session", "fresh-session"]
    client._cookiecloud = cookiecloud
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_subtitle.requests.get",
            side_effect=[_nav_response(), _player_response(code=-101), _player_response()],
        ) as get, patch(
            "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
            return_value=_cdn_response(),
        ):
            result = client.get_subtitle_result(URL)
    finally:
        loguru_logger.remove(sink)
    assert result is not None
    assert cookiecloud.get_sessdata.call_args_list == [
        call(), call(force_refresh=True)
    ]
    assert get.call_args_list[2].kwargs["headers"]["Cookie"] == "SESSDATA=fresh-session"
    logs = "".join(lines)
    assert "bilibili-sessdata-expired" in logs
    assert "stale-session" not in logs and "fresh-session" not in logs


def test_forced_refresh_is_rate_limited_for_five_minutes():
    client = _client()
    client._cookiecloud = Mock()
    client._cookiecloud.get_sessdata.return_value = "fresh"
    with patch(
        "video_transcript_api.downloaders.bilibili_subtitle.time.monotonic",
        side_effect=[100, 101, 401],
    ):
        assert client._force_refresh() == "fresh"
        assert client._force_refresh() is None
        assert client._force_refresh() == "fresh"
    assert client._cookiecloud.get_sessdata.call_count == 2


def test_ssrf_rejection_and_declared_size_limit_prevent_body_reads():
    client = _client()
    with patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request"
    ) as request:
        assert client._fetch_cues("https://evil.invalid/subtitle.json") == []
        request.assert_not_called()

    response = _cdn_response(headers={"Content-Length": str(10 * 1024 * 1024 + 1)})
    with patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
        return_value=response,
    ):
        assert client._fetch_cues("https://aisubtitle.hdslb.com/a.json") == []
    response.iter_content.assert_not_called()
    response.close.assert_called_once()


def test_newline_text_feeds_line_aware_llm_segmenter():
    result_text = "\n".join(cue["text"] for cue in _cues(count=3))
    segmenter = TextSegmenter(SimpleNamespace(max_segment_size=1000, segment_size=10))
    segments = segmenter.segment(result_text)
    assert len(segments) == 3
    assert segments == [cue["text"] for cue in _cues(count=3)]


def test_downloader_disable_and_text_compatibility_delegate():
    with patch(
        "video_transcript_api.downloaders.base.load_config",
        return_value={"bbdown": {"subtitle_enabled": False}},
    ):
        downloader = BilibiliDownloader()
    with patch(
        "video_transcript_api.downloaders.bilibili_subtitle.BilibiliSubtitleClient"
    ) as client_class:
        assert downloader.get_subtitle_result(URL) is None
        client_class.assert_not_called()

    downloader.config["bbdown"]["subtitle_enabled"] = True
    subtitle_client = Mock()
    subtitle_client.get_subtitle_result.return_value = SimpleNamespace(text="subtitle")
    downloader._subtitle_client = subtitle_client
    assert downloader.get_subtitle(URL) == "subtitle"


class _Queue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


class _Cache:
    def __init__(self):
        self.saved = []

    def get_cache(self, **kwargs):
        return None

    def save_cache(self, **kwargs):
        self.saved.append(kwargs)
        return {"files_loc": "cache-location"}

    def get_task_by_id(self, task_id):
        return None

    def update_task_status(self, task_id, status, **kwargs):
        return True

    def is_terminal_notification_pending(self, task_id):
        return False


class _PipelineBilibiliDownloader:
    def __init__(self, subtitle_result):
        self.subtitle_result = subtitle_result
        self.subtitle_calls = []
        self.get_download_info = Mock()
        self.download_file = Mock()

    def get_metadata(self, url):
        return VideoMetadata(
            video_id=f"{BV_ID}_p2",
            platform="bilibili",
            title="Pipeline title",
            author="Pipeline author",
            description="Pipeline description",
            duration=120,
        )

    def get_subtitle_result(self, url):
        self.subtitle_calls.append(url)
        return self.subtitle_result


def _pipeline_environment(monkeypatch, downloader):
    cache = _Cache()
    queue = _Queue()
    monkeypatch.setattr(transcription_service, "cache_manager", cache)
    monkeypatch.setattr(transcription_service, "llm_task_queue", queue)
    monkeypatch.setattr(
        transcription_service, "get_notification_router", lambda: MagicMock()
    )
    monkeypatch.setattr(
        transcription_service, "create_downloader", lambda url: downloader
    )
    return cache, queue


def test_process_transcription_subtitle_hit_skips_download_and_asr(monkeypatch):
    segments = _cues()
    downloader = _PipelineBilibiliDownloader(
        SubtitleResult(
            text="\n".join(cue["text"] for cue in segments),
            segments=segments,
            metadata={
                "source": "bilibili_wbi",
                "subtitle_lan": "ai-zh",
                "subtitle_is_ai": True,
            },
        )
    )
    cache, queue = _pipeline_environment(monkeypatch, downloader)
    transcriber = Mock()
    monkeypatch.setattr(transcription_service, "Transcriber", transcriber)

    result = transcription_service.process_transcription(
        task_id="bilibili-subtitle-hit", url=URL, use_speaker_recognition=False
    )

    assert result["status"] == "success"
    assert downloader.subtitle_calls == [URL]
    downloader.get_download_info.assert_not_called()
    downloader.download_file.assert_not_called()
    transcriber.assert_not_called()
    assert len(queue.items) == 1
    saved = cache.saved[0]
    assert saved["transcript_type"] == "capswriter"
    assert saved["extra_json_data"] == {
        "segments": segments,
        "source": "bilibili_wbi",
        "subtitle_lan": "ai-zh",
        "subtitle_is_ai": True,
    }


def test_process_transcription_subtitle_miss_falls_back_to_asr(
    monkeypatch, tmp_path
):
    media = tmp_path / "audio.m4a"
    media.write_bytes(b"mock-audio")
    downloader = _PipelineBilibiliDownloader(None)
    downloader.get_download_info.return_value = DownloadInfo(
        download_url=None,
        file_ext="m4a",
        filename=media.name,
        local_file=str(media),
        downloaded=True,
    )
    cache, queue = _pipeline_environment(monkeypatch, downloader)
    monkeypatch.setattr(
        transcription_service, "_ensure_audio_track", lambda path: 120.0
    )

    class FakeTranscriber:
        calls = []

        def __init__(self, output_dir):
            self.output_dir = output_dir
            self.capswriter_client = SimpleNamespace()

        def transcribe(self, path, output_base, **kwargs):
            self.calls.append((path, output_base, kwargs))
            return {
                "transcript": "ASR fallback transcript",
                "funasr_json_data": {"segments": []},
            }

    monkeypatch.setattr(transcription_service, "Transcriber", FakeTranscriber)
    result = transcription_service.process_transcription(
        task_id="bilibili-subtitle-miss", url=URL, use_speaker_recognition=False
    )

    assert result["status"] == "success"
    assert downloader.subtitle_calls == [URL]
    assert len(FakeTranscriber.calls) == 1
    assert cache.saved[0]["transcript_data"] == "ASR fallback transcript"
    assert queue.items[0]["transcript"] == "ASR fallback transcript"


@pytest.mark.parametrize("with_download_url", [False, True], ids=["speaker", "download_url"])
def test_process_transcription_asr_only_routes_never_probe_subtitles(
    monkeypatch, with_download_url
):
    downloader = _PipelineBilibiliDownloader(
        SubtitleResult(text="must not be consumed")
    )
    downloader.get_download_info.side_effect = ValueError("stop after route guard")
    _pipeline_environment(monkeypatch, downloader)
    if with_download_url:
        monkeypatch.setattr(
            "video_transcript_api.downloaders.generic.GenericDownloader.download_file",
            Mock(return_value=None),
        )

    result = transcription_service.process_transcription(
        task_id=f"bilibili-asr-only-{with_download_url}",
        url=URL,
        download_url="https://media.example/audio.m4a" if with_download_url else None,
        use_speaker_recognition=not with_download_url,
    )

    assert result["status"] == "failed"
    assert downloader.subtitle_calls == []
