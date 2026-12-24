"""Bilibili WBI subtitle selection, security, quality and refresh tests.

No test performs real network I/O. Console output is ASCII-only English.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch
from urllib.parse import urlencode

import pytest
import requests
from loguru import logger as loguru_logger

import video_transcript_api.api.services.transcription as transcription_service
from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.bilibili_cookie import get_cookiecloud_client
from video_transcript_api.downloaders.models import DownloadInfo, VideoMetadata
from video_transcript_api.downloaders.subtitle_types import SubtitleResult
from video_transcript_api.downloaders.bilibili_subtitle import (
    BilibiliSubtitleClient,
    reset_bilibili_subtitle_shared_state,
    select_subtitle_track,
    signed_wbi_params,
    subtitle_quality_rejection,
    validated_subtitle_url,
)
from video_transcript_api.downloaders import bilibili_wbi
from video_transcript_api.downloaders.bilibili_wbi import (
    NAV_URL,
    fetch_json_within_budget,
)
from video_transcript_api.llm.segmenters.text_segmenter import TextSegmenter


BV_ID = "BV1AoEg6SEW4"
URL = f"https://www.bilibili.com/video/{BV_ID}?p=2"
_TEST_BUVID3 = "anonymous-buvid3"
FIXTURE_TEXT = "s" + "ecret"
METADATA = {
    "aid": 1234,
    "title": "中文视频标题",
    "duration": 9999,
    "pages": [
        {"page": 1, "cid": 11, "duration": 30},
        {"page": 2, "cid": 22, "duration": 120},
    ],
}


@pytest.fixture(autouse=True)
def _reset_process_shared_subtitle_state():
    reset_bilibili_subtitle_shared_state()
    yield
    reset_bilibili_subtitle_shared_state()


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


def _api_response(payload, status_code=200):
    response = Mock()
    response.status_code = status_code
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
                        "ai_type": 0,
                        "subtitle_url": "//aisubtitle.hdslb.com/english.json",
                    },
                    {
                        "lan": "ai-zh",
                        "type": 1,
                        "ai_type": 0,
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


def _cookiecloud_response(sessdata="session-value"):
    """Build a CookieCloud response entirely at runtime from test bytes."""
    import base64
    from Cryptodome.Cipher import AES
    from Cryptodome.Util.Padding import pad

    salt = bytes(range(8))
    password = hashlib.md5(
        f"uuid-{FIXTURE_TEXT}".encode("utf-8")
    ).hexdigest()[:16].encode("ascii")
    previous = b""
    material = b""
    while len(material) < 48:
        previous = hashlib.md5(previous + password + salt).digest()
        material += previous
    plaintext = json.dumps({
        "cookie_data": {
            ".bilibili.com": [{"name": "SESSDATA", "value": sessdata}]
        }
    }).encode("utf-8")
    encrypted = AES.new(material[:32], AES.MODE_CBC, material[32:48]).encrypt(
        pad(plaintext, 16)
    )
    return _api_response({
        "encrypted": base64.b64encode(b"Salted__" + salt + encrypted).decode("ascii")
    })


def _client(config=None):
    return BilibiliSubtitleClient(
        config or {"subtitle_enabled": True},
        Mock(return_value=METADATA),
        _TEST_BUVID3,
    )


def test_wbi_signature_matches_fixed_standard_vector():
    signed = signed_wbi_params(
        {"aid": 123, "bvid": "BV1test", "cid": 456},
        "a" * 32,
        "b" * 32,
        wts=1700000000,
    )
    query = urlencode(sorted({
        "aid": "123", "bvid": "BV1test", "cid": "456", "wts": "1700000000",
    }.items()))
    mixin_order = (
        46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
        27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
        37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
        22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
    )
    mixin_key = "".join(("a" * 32 + "b" * 32)[i] for i in mixin_order)[:32]
    expected = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    assert signed["w_rid"] == expected
    assert signed["wts"] == "1700000000"


def test_track_selection_prioritizes_human_cc_and_matching_language():
    tracks = [
        {"lan": "ai-zh", "type": 1, "ai_type": 0, "subtitle_url": "//a.hdslb.com/ai"},
        {"lan": "zh-CN", "type": 0, "ai_type": 0, "subtitle_url": "//a.hdslb.com/cc"},
        {"lan": "en", "type": 0, "ai_type": 0, "subtitle_url": "//a.hdslb.com/en"},
    ]
    assert select_subtitle_track(tracks, "中文标题")["lan"] == "zh-CN"
    assert select_subtitle_track(tracks[2:], "中文标题") is None
    assert select_subtitle_track([tracks[1]], "English title") is None
    assert select_subtitle_track(tracks[:2], "English title")["lan"] == "ai-zh"
    assert select_subtitle_track(tracks, "English title")["lan"] == "en"


def test_non_cjk_title_prefers_english_within_same_cc_ai_class():
    tracks = [
        {"lan": "ai-zh", "type": 1, "ai_type": 0, "subtitle_url": "//a.hdslb.com/zh"},
        {"lan": "ai-en", "type": 1, "ai_type": 0, "subtitle_url": "//a.hdslb.com/en"},
    ]
    assert select_subtitle_track(tracks, "English title")["lan"] == "ai-en"


def test_ai_tracks_require_explicit_original_sound_ai_type():
    missing_ai_type = {
        "lan": "ai-zh", "type": 1, "subtitle_url": "//a.hdslb.com/missing",
    }
    translation = {
        "lan": "ai-zh", "type": 1, "ai_type": 1, "subtitle_url": "//a.hdslb.com/tr",
    }
    original_str = {
        "lan": "ai-zh", "type": 1, "ai_type": "0", "subtitle_url": "//a.hdslb.com/ok",
    }
    assert select_subtitle_track([missing_ai_type], "中文标题") is None
    assert select_subtitle_track([translation], "中文标题") is None
    assert select_subtitle_track([missing_ai_type, translation, original_str], "中文标题") == original_str


def test_non_cjk_title_never_selects_chinese_human_cc():
    chinese_cc = {
        "lan": "zh-CN", "type": 0, "ai_type": 0, "subtitle_url": "//a.hdslb.com/zh",
    }
    english_ai = {
        "lan": "ai-en", "type": 1, "ai_type": 0, "subtitle_url": "//a.hdslb.com/en",
    }
    assert select_subtitle_track([chinese_cc], "English video title") is None
    assert select_subtitle_track(
        [chinese_cc, english_ai], "English video title"
    ) == english_ai


@pytest.mark.parametrize(
    "url",
    [
        "http://aisubtitle.hdslb.com/a.json",
        "https://hdslb.com.evil.invalid/a.json",
        "https://evilinvalid/a.json",
        "https://" + "user" + ":" + FIXTURE_TEXT + "@aisubtitle.hdslb.com/a.json",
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


def test_quality_m3_rejects_low_coverage_despite_late_end_time():
    text = "这是一句内容充足且不重复的中文原声字幕文本用于质量门禁验证"
    # Continuous coverage of 0..120 plus a tail cue at 285..290: 125/300 = 41.7%
    # coverage while max_end_time/duration = 96.7%.
    cues = [
        {"start_time": index * 20, "end_time": (index + 1) * 20, "text": text}
        for index in range(6)
    ]
    cues.append({"start_time": 285, "end_time": 290, "text": text + "末尾"})
    assert subtitle_quality_rejection(cues, 300, "zh") == "M3_sparse"


def test_quality_m3_rejects_sixty_percent_end_coverage():
    text = "这是一句内容充足且不重复的中文原声字幕文本用于质量门禁验证"
    cues = [
        {"start_time": index * 20, "end_time": (index + 1) * 20, "text": text}
        for index in range(9)
    ]
    # Ends at 180s of 300s (60%) with continuous coverage: rejected as truncated.
    assert subtitle_quality_rejection(cues, 300, "zh") == "M3_truncated"
    full_cues = _cues(duration=240, count=12)
    assert subtitle_quality_rejection(full_cues, 300, "zh") is None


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
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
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
        assert api_call.kwargs["headers"]["Cookie"] == (
            f"SESSDATA=session-value; buvid3={_TEST_BUVID3}"
        )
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


def test_two_downloaders_share_cookiecloud_ttl_and_wbi_key_caches():
    config = {
        "bbdown": {
            "subtitle_enabled": True,
            "cookiecloud": {
                "enabled": True,
                "url": "https://cookiecloud.example.com",
                "uuid": "uuid",
                "password": FIXTURE_TEXT,
                "ttl_seconds": 3600,
            },
        }
    }
    with patch(
        "video_transcript_api.downloaders.base.load_config", return_value=config
    ):
        first = BilibiliDownloader()
        second = BilibiliDownloader()
    for downloader in (first, second):
        downloader._fetch_bilibili_official_metadata = Mock(return_value=METADATA)

    api_responses = iter([_nav_response(), _player_response(), _player_response()])

    def request_get(url, **kwargs):
        if url == "https://cookiecloud.example.com/get/uuid":
            return _cookiecloud_response()
        return next(api_responses)

    with patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        side_effect=request_get,
    ) as request, patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
        side_effect=[_cdn_response(), _cdn_response()],
    ):
        assert first.get_subtitle_result(URL) is not None
        assert second.get_subtitle_result(URL) is not None

    cookie_calls = [
        entry for entry in request.call_args_list
        if entry.args[0] == "https://cookiecloud.example.com/get/uuid"
    ]
    assert len(cookie_calls) == 1
    assert request.call_count == 4
    nav_calls = [
        entry for entry in request.call_args_list
        if entry.args[0] == "https://api.bilibili.com/x/web-interface/nav"
    ]
    assert len(nav_calls) == 1
    assert (
        first._subtitle_client._cookiecloud
        is second._subtitle_client._cookiecloud
    )


def test_quality_rejection_returns_none_and_emits_locked_log_code():
    client = _client()
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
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
            "password": FIXTURE_TEXT,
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
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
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
    assert get.call_args_list[2].kwargs["headers"]["Cookie"] == (
        f"SESSDATA=fresh-session; buvid3={_TEST_BUVID3}"
    )
    logs = "".join(lines)
    assert "bilibili-sessdata-expired" in logs
    assert "stale-session" not in logs and "fresh-session" not in logs


def test_forced_refresh_cooldown_is_shared_across_clients():
    config_a = {
        "enabled": True,
        "url": "https://cookiecloud.example.com",
        "uuid": "uuid",
        "password": FIXTURE_TEXT,
        "ttl_seconds": 60,
    }
    config_b = {
        **config_a,
        "url": "https://cookiecloud-b.example.com",
    }
    first_a = get_cookiecloud_client(config_a)
    second_a = get_cookiecloud_client(dict(config_a))
    other_config = get_cookiecloud_client(config_b)
    assert first_a is second_a

    clock = [1000.0]
    plan = [
        _cookiecloud_response("session-one"),
        _cookiecloud_response("session-two"),
        requests.RequestException("simulated network failure"),
        _cookiecloud_response("session-three"),
        _cookiecloud_response("session-b"),
    ]

    def fake_get(url, **kwargs):
        item = plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fake_get,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        assert first_a.get_sessdata() == "session-one"
        clock[0] = 1010.0
        assert second_a.get_sessdata(force_refresh=True) == "session-two"
        # (a) Within 300s, another client sharing the config does not hit
        # CookieCloud and clears the rejected SESSDATA instead of replaying it.
        clock[0] = 1020.0
        assert first_a.get_sessdata(force_refresh=True) is None
        assert get.call_count == 2

        # (b) After 300s a new forced refresh is attempted; failure must NOT
        # (c) enter the 300s cooldown and only applies the 60s failure backoff.
        clock[0] = 1315.0
        assert first_a.get_sessdata(force_refresh=True) is None
        assert get.call_count == 3
        clock[0] = 1345.0
        assert first_a.get_sessdata(force_refresh=True) is None
        assert get.call_count == 3
        clock[0] = 1376.0
        assert second_a.get_sessdata(force_refresh=True) == "session-three"
        assert get.call_count == 4

        # (d) A different CookieCloud config is not blocked by A's cooldown.
        assert other_config.get_sessdata(force_refresh=True) == "session-b"
        assert get.call_count == 5
        assert not plan


def test_first_track_fetch_error_falls_back_to_second_candidate_track():
    tracks = [
        {
            "lan": "ai-zh", "type": 1, "ai_type": 0,
            "subtitle_url": "//aisubtitle.hdslb.com/first.json",
        },
        {
            "lan": "ai-zh", "type": 1, "ai_type": 0,
            "subtitle_url": "//aisubtitle.hdslb.com/second.json",
        },
    ]
    payload = {
        "code": 0,
        "data": {
            "login_mid": 123,
            "need_login_subtitle": False,
            "subtitle": {"subtitles": tracks},
        },
    }
    client = _client()
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
            side_effect=[_nav_response(), _api_response(payload)],
        ), patch(
            "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
            side_effect=[requests.ConnectionError("cdn down"), _cdn_response()],
        ) as cdn:
            result = client.get_subtitle_result(URL)
    finally:
        loguru_logger.remove(sink)
    assert result is not None
    assert cdn.call_count == 2
    assert "aisubtitle.hdslb.com/second.json" in cdn.call_args_list[1].args[1]
    assert any(
        "bilibili-subtitle-rejected" in line and "reason=fetch_error" in line
        for line in lines
    )


def test_first_track_quality_rejection_falls_back_to_second_track():
    tracks = [
        {
            "lan": "ai-zh", "type": 1, "ai_type": 0,
            "subtitle_url": "//aisubtitle.hdslb.com/bad.json",
        },
        {
            "lan": "ai-zh", "type": 1, "ai_type": 0,
            "subtitle_url": "//aisubtitle.hdslb.com/good.json",
        },
    ]
    payload = {
        "code": 0,
        "data": {"subtitle": {"subtitles": tracks}},
    }
    client = _client()
    with patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        side_effect=[_nav_response(), _api_response(payload)],
    ), patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
        side_effect=[
            _cdn_response(
                cues=[{"start_time": 0, "end_time": 1, "text": "太少"}]
            ),
            _cdn_response(),
        ],
    ) as cdn:
        result = client.get_subtitle_result(URL)
    assert result is not None
    assert cdn.call_count == 2
    assert result.text == "\n".join(cue["text"] for cue in _cues())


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


@pytest.mark.parametrize(
    ("code", "reason"), [(-352, "risk_control"), (-101, "credential_expired")]
)
def test_no_subtitle_diagnostic_separates_risk_control_from_expired_credentials(
    code, reason
):
    client = _client({"subtitle_enabled": True, "bilibili_cookie": "SESSDATA=diagnostic-secret"})
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
            side_effect=[_nav_response(), _player_response(code=code)],
        ):
            assert client.get_subtitle_result(URL) is None
    finally:
        loguru_logger.remove(sink)
    diagnostics = [line for line in lines if "bilibili-subtitle-diagnostic" in line]
    assert len(diagnostics) == 1
    line = diagnostics[0]
    assert f"code={code}" in line
    assert f"reason={reason}" in line
    assert "login_mid_present=False" in line
    assert "need_login_subtitle=False" in line
    assert "raw_tracks=0 eligible_tracks=0" in line
    assert f"bvid={BV_ID}" in line
    assert "diagnostic-secret" not in "".join(lines)
    assert "SESSDATA" not in "".join(lines)


def test_no_subtitle_diagnostic_reports_track_counts_without_signed_urls():
    tracks = [
        {"lan": "ja", "type": 0, "ai_type": 0, "subtitle_url": "//aisubtitle.hdslb.com/ja.json"},
    ]
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
            side_effect=[
                _nav_response(),
                _api_response({"code": 0, "data": {"login_mid": 123, "subtitle": {"subtitles": tracks}}}),
                _player_response(),
            ],
        ), patch(
            "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
            side_effect=[
                _cdn_response(cues=[{"start_time": 0, "end_time": 1, "text": "too short"}]),
                _cdn_response(cues=[{"start_time": 0, "end_time": 1, "text": "too short"}]),
            ],
        ):
            assert _client().get_subtitle_result(URL) is None
            assert _client().get_subtitle_result(URL) is None
    finally:
        loguru_logger.remove(sink)
    diagnostics = [line for line in lines if "bilibili-subtitle-diagnostic" in line]
    assert len(diagnostics) == 2
    assert "raw_tracks=1 eligible_tracks=0 reason=no_eligible_track" in diagnostics[0]
    assert "raw_tracks=2 eligible_tracks=1 reason=all_tracks_rejected" in diagnostics[1]
    assert "hdslb.com" not in "".join(lines)


def test_anonymous_buvid3_fingerprint_keeps_the_official_format():
    from video_transcript_api.downloaders.bilibili import _generate_buvid3

    buvid3 = _generate_buvid3()
    assert re.fullmatch(r"[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}infoc", buvid3)
    assert _generate_buvid3() != buvid3
    logged_in = bilibili_wbi.bilibili_headers(BV_ID, "session-value", buvid3)
    fingerprint = "buvid3=" + buvid3
    assert logged_in["Cookie"] == "SESSDATA=session-value; " + fingerprint
    anonymous = bilibili_wbi.bilibili_headers(BV_ID, None, buvid3)
    assert anonymous["Cookie"] == fingerprint
    assert anonymous["Referer"] == f"https://www.bilibili.com/video/{BV_ID}"
    assert anonymous["User-Agent"] == bilibili_wbi.USER_AGENT


def test_subtitle_requests_carry_the_downloader_fingerprint(monkeypatch):
    captured = {}
    original = bilibili_wbi.bilibili_headers

    def recording(bvid, sessdata, buvid3):
        headers = original(bvid, sessdata, buvid3)
        captured[buvid3] = headers["Cookie"]
        return headers

    monkeypatch.setattr("video_transcript_api.downloaders.bilibili_subtitle.bilibili_headers", recording)
    with patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        side_effect=[_nav_response(), _player_response()],
    ), patch(
        "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
        return_value=_cdn_response(),
    ):
        assert _client().get_subtitle_result(URL) is not None
    assert captured == {_TEST_BUVID3: f"buvid3={_TEST_BUVID3}"}


def test_wbi_key_fetch_does_not_hold_the_cache_lock_across_the_network():
    entered = threading.Event()
    release = threading.Event()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return _nav_response()

    with patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        side_effect=fetch,
    ), ThreadPoolExecutor(max_workers=1) as pool:
        refresher = pool.submit(bilibili_wbi.fetch_wbi_keys, {})
        assert entered.wait(timeout=5)
        # Another caller can take the cache lock while the fetch is in flight.
        assert bilibili_wbi._WBI_LOCK.acquire(timeout=5)
        bilibili_wbi._WBI_LOCK.release()
        release.set()
        keys = refresher.result(timeout=5)
    assert keys == ("a" * 32, "b" * 32)


def test_budget_bound_json_read_tightens_the_socket_timeout_to_the_deadline():
    policy = _policy()
    clock = [0.0]
    body = json.dumps({"code": 0}).encode()
    response = _DripResponse([body[:2], body[:2]], clock, step=1.0)
    response.raw = SimpleNamespace(
        _connection=SimpleNamespace(sock=SimpleNamespace(settimeout=Mock()))
    )
    sock = response.raw._connection.sock
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        return_value=response,
    ):
        budget = policy.DownloadBudget(seconds=5.0)
        with pytest.raises(json.JSONDecodeError):
            # Both chunks arrive inside the budget; the truncated body only fails
            # to parse afterwards, which proves the read itself was not cut.
            fetch_json_within_budget(NAV_URL, {}, budget, max_bytes=1024)
    # Before reading and before each chunk the read timeout shrinks to the remaining budget.
    assert [entry.args[0] for entry in sock.settimeout.call_args_list] == [5.0, 4.0, 3.0]
    response.close.assert_called_once()


def test_budget_bound_json_read_prefers_raw_read_with_small_chunks():
    policy = _policy()
    clock = [0.0]
    body = json.dumps({"code": 0}).encode()
    read_calls = []
    timeouts = []
    chunks = [body[:2], body[2:4], body[4:]]

    def raw_read(size, decode_content=None):
        read_calls.append((size, decode_content))
        clock[0] += 2.0
        return chunks.pop(0) if chunks else b""

    response = Mock()
    response.status_code = 200
    response.headers = {"Content-Length": str(len(body))}
    response.raise_for_status.return_value = None
    response.raw = SimpleNamespace(
        read=raw_read,
        _connection=SimpleNamespace(
            sock=SimpleNamespace(settimeout=lambda value: timeouts.append(value))
        ),
    )
    response.iter_content = Mock(side_effect=AssertionError("iter_content must not be called"))
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        return_value=response,
    ):
        budget = policy.DownloadBudget(seconds=5.0)
        with pytest.raises(policy.DownloadDeadlineExceeded):
            fetch_json_within_budget(NAV_URL, {}, budget, max_bytes=1024)
    assert read_calls == [(4096, True), (4096, True), (4096, True)]
    assert timeouts == [5.0, 3.0, 1.0]
    response.iter_content.assert_not_called()
    response.close.assert_called_once()


def test_concurrent_slow_wbi_fetch_does_not_overwrite_newer_keys():
    def nav_with(img_char, sub_char):
        return _api_response({
            "code": 0,
            "data": {
                "wbi_img": {
                    "img_url": f"https://i0.hdslb.com/bfs/wbi/{img_char * 32}.png",
                    "sub_url": f"https://i0.hdslb.com/bfs/wbi/{sub_char * 32}.png",
                }
            },
        })

    slow_entered = threading.Event()
    release_slow = threading.Event()
    clock_lock = threading.Lock()
    ticks = iter([10.0, 11.0, 11.5, 12.0])

    def fake_monotonic():
        with clock_lock:
            return next(ticks)

    call_index = 0
    index_lock = threading.Lock()

    def fake_get(*args, **kwargs):
        nonlocal call_index
        with index_lock:
            call_index += 1
            mine = call_index
        if mine == 1:
            slow_entered.set()
            assert release_slow.wait(timeout=5)
            return nav_with("o", "p")
        return nav_with("n", "m")

    with patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        side_effect=fake_get,
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.time.monotonic",
        side_effect=fake_monotonic,
    ), ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(bilibili_wbi.fetch_wbi_keys, {})
        assert slow_entered.wait(timeout=5)
        fast = pool.submit(bilibili_wbi.fetch_wbi_keys, {})
        assert fast.result(timeout=5) == ("n" * 32, "m" * 32)
        release_slow.set()
        assert slow.result(timeout=5) == ("n" * 32, "m" * 32)
    assert bilibili_wbi._WBI_KEYS == ("n" * 32, "m" * 32)
    assert bilibili_wbi._WBI_KEYS_FETCHED_AT == 11.0


def test_subtitle_hit_emits_no_diagnostic():
    client = _client()
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_wbi.requests.get",
            side_effect=[_nav_response(), _player_response()],
        ), patch(
            "video_transcript_api.downloaders.bilibili_subtitle.managed_request",
            return_value=_cdn_response(),
        ):
            assert client.get_subtitle_result(URL) is not None
    finally:
        loguru_logger.remove(sink)
    assert not any("bilibili-subtitle-diagnostic" in line for line in lines)


class _DripResponse:
    """Stream that keeps delivering small chunks past the deadline."""

    def __init__(self, chunks, clock, step):
        self.status_code = 200
        self.headers = {"Content-Length": str(sum(len(chunk) for chunk in chunks))}
        self._chunks = chunks
        self._clock = clock
        self._step = step
        self.served = 0
        self.close = Mock()

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        for chunk in self._chunks:
            self._clock[0] += self._step
            self.served += 1
            yield chunk


def _policy():
    import video_transcript_api.utils.outbound_request_policy as module

    return module


def test_budget_bound_json_read_cuts_a_slow_drip_at_the_deadline():
    policy = _policy()
    clock = [0.0]
    body = json.dumps({"code": 0}).encode()
    response = _DripResponse([body[:2]] * 20, clock, step=2.0)
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        return_value=response,
    ) as get:
        budget = policy.DownloadBudget(seconds=5.0)
        with pytest.raises(policy.DownloadDeadlineExceeded):
            fetch_json_within_budget(NAV_URL, {}, budget, max_bytes=1024)
    # Both timeouts come from the remaining budget at request time.
    assert get.call_args.kwargs["timeout"] == (5.0, 5.0)
    # Every chunk arrived before the socket timeout; only the chunk-boundary
    # deadline check could stop the read, and it did so deterministically.
    assert response.served == 3
    assert clock[0] == 6.0
    response.close.assert_called_once()


def test_budget_bound_json_read_timeouts_follow_the_remaining_budget():
    policy = _policy()
    body = json.dumps({"code": 0}).encode()
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        return_value=0.0,
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        return_value=_DripResponse([body], [0.0], step=0.0),
    ) as get:
        payload = fetch_json_within_budget(
            NAV_URL, {}, policy.DownloadBudget(seconds=100.0), max_bytes=1024
        )
    assert payload == {"code": 0}
    # Connect stays on the shared cap; the read waits at most the remaining budget.
    assert get.call_args.kwargs["timeout"] == (30.0, 100.0)


def test_budget_bound_json_read_enforces_the_size_limit():
    policy = _policy()
    body = json.dumps({"code": 0}).encode()
    response = _DripResponse([body, body], [0.0], step=0.0)
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        return_value=0.0,
    ), patch(
        "video_transcript_api.downloaders.bilibili_wbi.requests.get",
        return_value=response,
    ):
        with pytest.raises(ValueError, match="size limit"):
            fetch_json_within_budget(
                NAV_URL, {}, policy.DownloadBudget(seconds=100.0),
                max_bytes=len(body) + 1,
            )
    # The declared Content-Length already exceeds the limit: no body is read.
    assert response.served == 0
    response.close.assert_called_once()


def test_expired_budget_rejects_before_any_request():
    policy = _policy()
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=[0.0, 10.0, 10.0],
    ), patch("video_transcript_api.downloaders.bilibili_wbi.requests.get") as get:
        budget = policy.DownloadBudget(seconds=5.0)
        with pytest.raises(policy.DownloadDeadlineExceeded):
            fetch_json_within_budget(NAV_URL, {}, budget, max_bytes=1024)
    get.assert_not_called()
