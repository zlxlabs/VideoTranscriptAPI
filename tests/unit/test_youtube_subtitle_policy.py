"""Offline contract for YouTube original-audio admission and cache publication."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from requests import Response

from video_transcript_api.api.services import transcription
from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from video_transcript_api.downloaders.models import VideoMetadata
from video_transcript_api.downloaders.youtube import YoutubeDownloader
from video_transcript_api.downloaders.youtube_subtitle_policy import (
    SubtitleTrack,
    choose_subtitle,
    language_family,
)

VIDEO_ID = "EcePrToa9vE"
URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
BASE_URL = "https://youtube-api.example"
XML = b'<transcript><text start="0" dur="1">Provider caption</text></transcript>'
SRT = b"1\n00:00:00,000 --> 00:00:01,000\nProvider caption\n"


@pytest.fixture
def make_downloader(tmp_path, monkeypatch):
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.DEBUG_DIR", str(tmp_path))

    def make(policy=None, *, server=False):
        config = {"youtube_api_server": {"enabled": server, "base_url": BASE_URL, "api_key": "test"}}
        if policy:
            config["youtube"] = {"subtitle_policy": policy}
        monkeypatch.setattr("video_transcript_api.downloaders.base.load_config", lambda: config)
        return YoutubeDownloader()

    return make


def response(body):
    result = Response()
    result.status_code = 200
    result.encoding = "utf-8"
    result._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return result


@pytest.mark.parametrize("language", ["zh-Hans", "zh-Hant", "zh-CN", "zh-TW", "zh-HK", "ZH-sg", "cmn"])
def test_chinese_variants_share_a_family(language):
    assert language_family(language) == "zh"


@pytest.mark.parametrize(
    "tracks,title,description,audio,policy,expected",
    [
        ([SubtitleTrack("yue")], "", "", "cmn", "original_only", None),
        ([SubtitleTrack("yue", is_auto=True)], "", "", "yue-HK", "original_only", "yue"),
        ([SubtitleTrack("zh-Hans", is_auto=True), SubtitleTrack("cmn")], "", "", "zh-TW", "original_only", "cmn"),
        ([SubtitleTrack("en"), SubtitleTrack("zh")], "2026", "", None, "original_only", None),
        ([SubtitleTrack("fr")], "2026", "", None, "original_only", None),
        ([SubtitleTrack("fr")], "How cameras work", "", None, "original_only", None),
        ([SubtitleTrack("fr")], "2026", "", None, "manual_only", None),
        ([SubtitleTrack("en")], "中文標題", "", None, "original_only", None),
        ([SubtitleTrack("en", is_auto=True)], "Recetas faciles para todos", "", None, "original_only", None),
        ([SubtitleTrack("en"), SubtitleTrack("ko", is_auto=True)], "Episode 12", "한국어 설명", None, "original_only", None),
        ([SubtitleTrack("zh", is_auto=True)], "123 !!!", "中文描述", None, "original_only", None),
        ([SubtitleTrack("en", is_auto=True)], f"youtube_{VIDEO_ID}", "How are you", None, "original_only", None),
        ([SubtitleTrack("en", is_auto=True)], "How are you", "中文描述", None, "original_only", "en"),
        ([SubtitleTrack("en")], "Python Tutorial", "中文描述", None, "original_only", None),
        ([SubtitleTrack("zh")], "Python Tutorial", "中文描述", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "AI 中文字幕", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "UK 官方中字", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "官方中字", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "中文字幕", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "双语", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "熟肉", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "翻译", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "机翻", "", None, "original_only", None),
        ([SubtitleTrack("zh-Hans")], "字幕版", "", None, "original_only", None),
        ([SubtitleTrack("yue")], "纯汉字粤语标题", "", None, "original_only", "yue"),
        ([SubtitleTrack("zh-Hans"), SubtitleTrack("yue")], "纯汉字粤语标题", "", None, "original_only", None),
        ([SubtitleTrack("zh"), SubtitleTrack("yue", is_auto=True)], "纯汉字粤语标题", "", None, "manual_only", None),
        ([SubtitleTrack("yue")], "纯汉字粤语标题", "", "zh", "original_only", None),
        ([SubtitleTrack("yue"), SubtitleTrack("zh")], "纯汉字粤语标题", "", "zh", "original_only", "zh"),
        ([SubtitleTrack("en"), SubtitleTrack("live_chat_replay")], "", "", None, "original_only", None),
        ([SubtitleTrack("en", is_translated=True)], "", "", "en", "original_only", None),
        ([SubtitleTrack("en", url="https://example.test?lang=ja&tlang=")], "", "", "en", "original_only", None),
        ([SubtitleTrack("en", is_auto=True)], "How are you", "", "en", "manual_only", None),
        ([SubtitleTrack("en")], "How are you", "", "en", "manual_only", "en"),
        ([SubtitleTrack("en")], "How are you", "", "en", "off", None),
        ([SubtitleTrack("han")], "", "", "han", "original_only", "han"),
        ([SubtitleTrack("zh")], "", "", "han", "original_only", None),
        ([SubtitleTrack("yue")], "", "", "han", "original_only", None),
        ([SubtitleTrack("zh"), SubtitleTrack("yue"), SubtitleTrack("han")], "", "", "han", "original_only", "han"),
        ([SubtitleTrack("en")], None, "", None, "original_only", None),
        (
            [SubtitleTrack("zh-Hans")],
            "错过黑五不要慌！Gemini Pro 3 个月低价订阅｜实测 Antigravity 全模型可用",
            "",
            None,
            "original_only",
            None,
        ),
        (
            [SubtitleTrack("zh-Hans"), SubtitleTrack("en", is_auto=True)],
            "错过黑五不要慌！Gemini Pro 3 个月低价订阅｜实测 Antigravity 全模型可用",
            "",
            "zh",
            "original_only",
            "zh-Hans",
        ),
    ],
)
def test_policy_matrix(tracks, title, description, audio, policy, expected):
    selection = choose_subtitle(tracks, title=title, description=description, audio_language=audio, policy=policy)
    assert (selection[1]["subtitle_lan"] if selection else None) == expected


def test_invalid_audio_language_is_not_persisted_in_provenance():
    selection = choose_subtitle([SubtitleTrack("zh-Hans")], title="纯中文原声标题", audio_language="und")
    assert selection is not None
    assert selection[1]["subtitle_lan"] == "zh-Hans"
    assert selection[1]["subtitle_decision_reason"] == "script_language_match"
    assert selection[1]["audio_language"] is None


@pytest.mark.parametrize("provider", ["local", "tikhub"])
@pytest.mark.parametrize(
    "title,tracks,audio,expected_index,reason",
    [
        ("原声中文标题", [("en", "&kind=asr"), ("zh-Hans", "")], None, 1, "script_language_match"),
        ("原声中文标题", [("en", "&kind=asr"), ("zh-Hans", "&tlang=zh-Hans")], None, None, None),
        ("原声中文标题", [("en", "&kind=asr")], None, None, None),
        ("Translated headline", [("zh-Hans", ""), ("en", "&kind=asr"), ("en", "")], "en-US", 2, "audio_language_match"),
        ("How the talk began", [("zh-Hans", ""), ("en", "&kind=asr")], None, 1, "script_language_match"),
        ("How AI Works - 中文字幕", [("zh-Hans", ""), ("en", "&kind=asr")], None, None, None),
        ("TED Talk: Sleep (官方中字)", [("zh-Hans", "")], None, None, None),
        ("Python Tutorial 中文教程", [("zh-Hans", "")], None, None, None),
        ("Python Tutorial 中文教程", [("zh-Hans", ""), ("en", "&kind=asr")], "en", 1, "audio_language_match"),
        ("人工智慧發展簡介：AI 時代", [("zh-Hans", "")], None, None, None),
        ("AI 中文字幕", [("zh-Hans", "")], None, None, None),
        ("UK 官方中字", [("zh-Hans", "")], None, None, None),
        ("纯汉字粤语标题", [("yue", "")], None, 0, "script_language_match"),
        ("纯汉字粤语标题", [("zh-Hans", ""), ("yue", "")], None, None, None),
        ("纯汉字粤语标题", [("yue", "")], "zh", None, None),
        ("日本のインタビュー", [("en", "&kind=asr"), ("ja", "&kind=asr")], None, 1, "script_language_match"),
        ("한국어 인터뷰", [("en", "&kind=asr")], None, None, None),
        ("123 !!!", [("en", "&kind=asr")], None, None, None),
        ("How the talk began", [("en", "&kind=asr")], None, 0, "script_language_match"),
    ],
)
def test_local_and_tikhub_admit_the_same_track(
    provider, title, tracks, audio, expected_index, reason, make_downloader, monkeypatch
):
    downloader = make_downloader()
    items = [{"code": lang, "url": f"https://captions.example/{i}?lang={lang}{query}"}
             for i, (lang, query) in enumerate(tracks)]
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": title, "audio_language": audio, "subtitles": {"items": items},
        "audios": {"items": [{"url": "https://audio.example/original.m4a"}]},
    }})
    info = downloader.get_video_info(URL)
    assert info["subtitle_items"] == items
    listings = [SimpleNamespace(
        language_code=lang, is_generated="kind=asr" in query, _url=item["url"],
        fetch=Mock(return_value=[SimpleNamespace(text="Provider caption", start=0, duration=1)]),
    ) for (lang, query), item in zip(tracks, items)]
    downloader.ytt_api.list = Mock(return_value=listings if provider == "local" else [])
    get = Mock(return_value=response(XML))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)
    result = downloader.get_subtitle_result(URL, title=title, description="")
    downloader.make_api_request.assert_called_once()
    downloader.ytt_api.list.assert_called_once_with(VIDEO_ID)
    if expected_index is None:
        assert result is None
        get.assert_not_called()
        assert all(not listing.fetch.called for listing in listings)
        return
    lang, query = tracks[expected_index]
    assert result.text == "Provider caption"
    assert result.segments == [{"text": "Provider caption", "start_time": 0, "end_time": 1}]
    assert result.metadata == {
        "source": "youtube_subtitle", "subtitle_lan": lang, "subtitle_is_ai": "kind=asr" in query,
        "subtitle_decision_reason": reason, "audio_language": audio,
    }
    if provider == "tikhub":
        get.assert_called_once_with(items[expected_index]["url"], timeout=30)
    else:
        get.assert_not_called()
        assert [i for i, listing in enumerate(listings) if listing.fetch.called] == [expected_index]


@pytest.mark.parametrize("via_url", [True, False])
def test_tikhub_download_info_locks_original_audio(via_url, make_downloader):
    downloader = make_downloader()
    original = "https://audio.example/zh.m4a" + ("?acont=original" if via_url else "")
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the story began",
        "audios": {"items": [
            {"url": "https://audio.example/en.m4a?acont=dubbed-auto", "language": "en", "isOriginal": True},
            {"url": "https://audio.example/es.m4a", "audioTrack": {"isAutoDubbed": True}},
            {"url": original, "audioTrack": {"id": "zh-Hant.0", "isOriginal": not via_url}},
        ]},
    }})
    assert downloader.get_download_info(URL).download_url == original
    assert downloader.get_video_info(URL)["audio_language"] == "zh-Hant"
    downloader.make_api_request.assert_called_once()


@pytest.mark.parametrize("entry", [{"code": "en-orig"}, {"code": "en", "isAuto": True}])
def test_tikhub_manual_only_rejects_structured_automatic_tracks(entry, make_downloader, monkeypatch):
    downloader = make_downloader("manual_only")
    downloader.ytt_api.list = Mock(return_value=[])
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the talk began", "subtitles": {"items": [{**entry, "url": "https://captions.example/en"}]},
    }})
    get = Mock(side_effect=AssertionError("Automatic subtitle was downloaded"))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)
    assert downloader.get_subtitle_result(URL) is None
    get.assert_not_called()


@pytest.mark.parametrize(
    "tracks,audio_language,expected_index",
    [
        ([""], None, None),
        (["", "?acont=dubbed-auto"], None, None),
        (["", {"audioTrack": {"isDubbed": True}}], None, None),
        ([{"language": "en"}, {"language": "en"}], None, None),
        (["", ""], None, None),
        ([{"language": "en"}, "?acont=dubbed-auto"], "en-US", 0),
        ([{"language": "en"}, "?acont=dubbed-auto"], "zh", None),
        ([{"audioTrack": {"id": "en.4"}}, "?acont=dubbed-auto"], None, 0),
    ],
)
def test_tikhub_ambiguous_audio_requires_independent_evidence(tracks, audio_language, expected_index, make_downloader):
    downloader = make_downloader()
    items = []
    for index, track in enumerate(tracks):
        url = f"https://audio.example/{index}.m4a"
        items.append({"url": url + track} if isinstance(track, str) else {"url": url, **track})
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the story began", "audio_language": audio_language, "audios": {"items": items},
    }})

    info = downloader.get_video_info(URL)
    expected_url = items[expected_index]["url"] if expected_index is not None else None
    assert info["video_title"] == "How the story began"
    assert info["author"]
    assert info["subtitle_items"] == []
    assert info["download_url"] == expected_url
    assert (info["filename"] is None) is (expected_url is None)
    assert downloader.get_download_info(URL).download_url == expected_url
    downloader.make_api_request.assert_called_once()


def test_tikhub_metadata_survives_when_no_original_audio_is_available(make_downloader):
    downloader = make_downloader()
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the talk began",
        "audio_language": "en",
        "audios": {"items": [{"url": "https://audio.example/en.m4a?acont=dubbed-auto"}]},
    }})
    assert downloader.get_metadata(URL).title == "How the talk began"
    assert downloader.get_download_info(URL).download_url is None
    downloader.make_api_request.assert_called_once()


def test_tikhub_original_audio_tolerates_unlabeled_peer_and_malformed_items(make_downloader):
    downloader = make_downloader()
    first = "https://audio.example/0.m4a?acont=ORIGINAL"
    second = "https://audio.example/1.m4a?acont=original"
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the story began",
        "audios": {"items": [
            "not-a-dict",
            {"url": 123},
            {"url": first, "audioTrack": "not-a-dict"},
            {"url": second, "language": "zh-Hant"},
        ]},
    }})
    info = downloader.get_video_info(URL)
    assert info["download_url"] == second
    assert info["audio_language"] == "zh-Hant"
    downloader.make_api_request.assert_called_once()


@pytest.mark.parametrize(
    "items,audio_language,expected_index,expected_language",
    [
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original", "audioTrack": "not-a-dict"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "zh-Hant"},
            ],
            "en",
            None,
            None,
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original", "language": "zh-Hant"},
            ],
            "en",
            None,
            None,
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original", "audioTrack": "not-a-dict"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "en-GB"},
            ],
            "en",
            1,
            "en-GB",
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original"},
                {"url": "https://audio.example/1.m4a?acont=original"},
            ],
            "en",
            0,
            "en",
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original", "language": "en"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "zh-Hant"},
            ],
            None,
            None,
            None,
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=original", "language": "en"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "zh-Hant"},
            ],
            "en",
            None,
            None,
        ),
        (
            [
                {"url": "https://audio.example/0.m4a?acont=dubbed-auto", "language": "zh-Hant"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "en"},
            ],
            "en",
            1,
            "en",
        ),
        (
            [
                {"url": "https://audio.example/0.m4a", "language": "en-GB"},
            ],
            "en-US",
            0,
            "en-GB",
        ),
    ],
)
def test_tikhub_original_audio_same_track_and_conflict_fail_closed(
    items, audio_language, expected_index, expected_language, make_downloader
):
    downloader = make_downloader()
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "How the story began",
        "audio_language": audio_language,
        "audios": {"items": items},
    }})
    info = downloader.get_video_info(URL)
    expected_url = items[expected_index]["url"] if expected_index is not None else None
    assert info["download_url"] == expected_url
    assert info["audio_language"] == expected_language
    downloader.make_api_request.assert_called_once()


def test_tikhub_original_audio_conflict_blocks_subtitle_admission(make_downloader, monkeypatch):
    downloader = make_downloader()
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "Translated headline",
        "audio_language": "en",
        "audios": {"items": [
            {"url": "https://audio.example/0.m4a?acont=original", "language": "zh-Hant"},
        ]},
        "subtitles": {"items": [
            {"code": "en", "url": "https://captions.example/0?lang=en"},
        ]},
    }})
    downloader.ytt_api.list = Mock(return_value=[])
    get = Mock(side_effect=AssertionError("Conflicting subtitle was downloaded"))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)
    assert downloader.get_subtitle_result(URL, title="Translated headline", description="") is None
    downloader.make_api_request.assert_called_once()
    get.assert_not_called()


@pytest.mark.parametrize(
    "title,audio_language,audio_items,subtitle_items",
    [
        (
            "How the story began",
            "en",
            [{"url": "https://audio.example/0.m4a?acont=original", "language": "zh-Hant"}],
            [
                {"code": "en", "url": "https://captions.example/0?lang=en"},
                {"code": "zh-Hant", "url": "https://captions.example/1?lang=zh-Hant"},
            ],
        ),
        (
            "关于这个故事的中文标题",
            None,
            [
                {"url": "https://audio.example/0.m4a?acont=original", "language": "en"},
                {"url": "https://audio.example/1.m4a?acont=original", "language": "zh-Hant"},
            ],
            [{"code": "zh-Hant", "url": "https://captions.example/0?lang=zh-Hant"}],
        ),
    ],
)
def test_tikhub_original_audio_conflict_blocks_title_inference_fallback(
    title, audio_language, audio_items, subtitle_items, make_downloader, monkeypatch
):
    downloader = make_downloader()
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": title,
        "audio_language": audio_language,
        "audios": {"items": audio_items},
        "subtitles": {"items": subtitle_items},
    }})
    downloader.ytt_api.list = Mock(return_value=[])
    get = Mock(side_effect=AssertionError("Conflicting subtitle was downloaded"))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)
    assert downloader.get_subtitle_result(URL, title=title, description="") is None
    downloader.make_api_request.assert_called_once()
    get.assert_not_called()


def test_tikhub_original_audio_conflict_cached_blocks_local_ytt_fallback(make_downloader, monkeypatch):
    downloader = make_downloader()
    title = "How the story began"
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": title,
        "audio_language": "en",
        "audios": {"items": [
            {"url": "https://audio.example/0.m4a?acont=original", "language": "zh-Hant"},
        ]},
        "subtitles": {"items": [
            {"code": "en", "url": "https://captions.example/0?lang=en"},
        ]},
    }})
    track = SimpleNamespace(
        language_code="en",
        is_generated=False,
        _url="https://captions.example/0?lang=en",
        fetch=Mock(side_effect=AssertionError("Conflicting local subtitle was fetched")),
    )
    downloader.ytt_api.list = Mock(return_value=[track])
    get = Mock(side_effect=AssertionError("Conflicting subtitle was downloaded"))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)

    info = downloader.get_video_info(URL)
    assert info["download_url"] is None
    assert info["audio_language"] is None
    assert info["audio_language_conflict"] is True
    assert downloader.get_subtitle_result(URL, title=title, description="") is None
    downloader.ytt_api.list.assert_not_called()
    track.fetch.assert_not_called()
    get.assert_not_called()
    downloader.make_api_request.assert_called_once()


def test_tikhub_non_conflicting_unknown_audio_keeps_title_inference(make_downloader, monkeypatch):
    downloader = make_downloader()
    title = "How the story began"
    subtitle_url = "https://captions.example/0?lang=en"
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": title,
        "audio_language": None,
        "audios": {"items": [{"url": "https://audio.example/0.m4a"}]},
        "subtitles": {"items": [{"code": "en", "url": subtitle_url}]},
    }})
    downloader.ytt_api.list = Mock(return_value=[])
    get = Mock(return_value=response(XML))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)

    info = downloader.get_video_info(URL)
    assert info["audio_language_conflict"] is False
    result = downloader.get_subtitle_result(URL, title=title, description="")
    assert result is not None
    assert result.text == "Provider caption"
    assert result.metadata["subtitle_decision_reason"] == "script_language_match"
    get.assert_called_once_with(subtitle_url, timeout=30)


def test_lookup_off_never_lists_or_downloads_subtitles(make_downloader):
    downloader = make_downloader("off")
    downloader.ytt_api.list = Mock()
    downloader.make_api_request = Mock()
    assert downloader.get_subtitle_result(URL) is None
    downloader.ytt_api.list.assert_not_called()
    downloader.make_api_request.assert_not_called()


@pytest.fixture
def api_payload():
    # Captured from the paired server's TaskResponse.model_dump_json / build_files_response.
    return json.loads('''{
      "task_id": null,
      "status": "completed",
      "video_id": "EcePrToa9vE",
      "video_url": "https://www.youtube.com/watch?v=EcePrToa9vE",
      "priority": null,
      "video_info": {
        "title": "Server video", "author": null, "channel_id": null, "duration": 12,
        "description": null, "upload_date": null, "view_count": null, "thumbnail": null,
        "audio_language": "en-US"
      },
      "files": {
        "audio": null,
        "transcript": {
          "url": "/api/v1/files/a2345678-1234-4123-8123-123456789012.srt",
          "size": 49, "format": "srt", "bitrate": null, "language": "en", "is_auto": false,
          "audio_language": "en-GB", "decision_reason": "audio_language_match"
        }
      },
      "error": null,
      "cache_hit": true,
      "request": {"include_audio": false, "include_transcript": true},
      "result": {
        "has_transcript": true, "audio_fallback": false, "reused_audio": false,
        "reused_transcript": true, "partial_success": false, "failure_details": null
      },
      "position": null, "estimated_wait": null, "progress": null,
      "created_at": "2026-12-30T00:00:00Z", "started_at": null, "completed_at": null,
      "expires_at": null, "message": null
    }''')


@pytest.fixture
def worker_cache(bound_test_runtime, monkeypatch):
    monkeypatch.setattr(transcription, "_handoff_to_llm_stage", Mock(return_value=None))
    return bound_test_runtime.cache_manager


def test_standard_worker_passes_existing_metadata_and_publishes_local_provenance(
    worker_cache, make_downloader, monkeypatch
):
    downloader = make_downloader()
    downloader.get_metadata = Mock(return_value=VideoMetadata(
        video_id=VIDEO_ID, platform="youtube", title="How the talk began", author="", description="English audio",
    ))
    downloader.make_api_request = Mock(side_effect=AssertionError("Repeated metadata request"))
    track = SimpleNamespace(language_code="en", is_generated=True, fetch=Mock(return_value=[
        SimpleNamespace(text="Local caption", start=0, duration=1),
    ]))
    downloader.ytt_api.list = Mock(return_value=[track])
    monkeypatch.setattr(transcription, "create_downloader", lambda _url: downloader)
    task = worker_cache.create_task(URL, platform="youtube", media_id=VIDEO_ID)

    assert transcription.process_transcription(task["task_id"], URL)["status"] == "success"
    track.fetch.assert_called_once_with()
    downloader.make_api_request.assert_not_called()
    snapshot = worker_cache.get_cache_strict("youtube", VIDEO_ID, use_speaker_recognition=False)
    assert snapshot["transcript_data"] == "Local caption"
    assert snapshot["transcript_meta"] == {
        "source": "youtube_subtitle", "subtitle_lan": "en", "subtitle_is_ai": True,
        "subtitle_decision_reason": "script_language_match", "audio_language": None,
        "has_capswriter_signature": False,
    }


@pytest.mark.parametrize("policy,has_original", [("original_only", True), ("off", True), ("original_only", False)])
def test_standard_worker_uses_asr_when_subtitles_are_rejected_or_off(
    worker_cache, bound_test_runtime, make_downloader, policy, has_original, monkeypatch, tmp_path
):
    downloader = make_downloader(policy)
    bound_test_runtime.config["youtube"] = {"subtitle_policy": policy}
    original_audio = "https://audio.example/zh.m4a?acont=original"
    items = [{"url": original_audio}] if has_original else [
        {"url": "https://audio.example/unverified.m4a"},
        {"url": "https://audio.example/dub.m4a?acont=dubbed-auto"},
    ]
    downloader.make_api_request = Mock(return_value={"code": 200, "data": {
        "title": "原声中文标题", "audios": {"items": items},
        "subtitles": {"items": [{"code": "en", "url": "https://captions.example/?kind=asr"}]},
    }})
    track = SimpleNamespace(language_code="en", is_generated=True, fetch=Mock())
    downloader.ytt_api.list = Mock(return_value=[track])
    audio_file = tmp_path / "original.m4a"
    audio_file.write_bytes(b"audio")
    downloader.download_audio_for_transcription = Mock(return_value=None if has_original else {"audio_path": str(audio_file)})
    downloader.download_file = Mock(return_value=str(audio_file))
    get = Mock(side_effect=AssertionError("Rejected subtitle was downloaded"))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube.requests.get", get)
    monkeypatch.setattr(transcription, "create_downloader", lambda _url: downloader)
    monkeypatch.setattr(transcription, "_ensure_audio_track", lambda _path: 12.0)
    asr = Mock(return_value={
        "transcript": "Original audio transcript",
        "funasr_json_data": {"task_id": "caps-task", "file_name": audio_file.name},
    })
    monkeypatch.setattr(transcription, "Transcriber", lambda **kwargs: SimpleNamespace(transcribe=asr))
    if policy == "off":
        worker_cache.save_cache(
            platform="youtube", url=URL, media_id=VIDEO_ID, use_speaker_recognition=False,
            transcript_data="Previously admitted caption", transcript_type="capswriter",
            extra_json_data={"source": "youtube_subtitle", "subtitle_decision_reason": "audio_language_match",
                             "subtitle_is_ai": False},
        )
    task = worker_cache.create_task(URL, platform="youtube", media_id=VIDEO_ID)

    assert transcription.process_transcription(task["task_id"], URL)["status"] == "success"
    assert downloader.ytt_api.list.call_count == (policy != "off")
    track.fetch.assert_not_called()
    get.assert_not_called()
    downloader.make_api_request.assert_called_once()
    downloader.download_audio_for_transcription.assert_called_once_with(URL)
    if has_original:
        downloader.download_file.assert_called_once()
        assert downloader.download_file.call_args.args[0] == original_audio
    else:
        downloader.download_file.assert_not_called()
    asr.assert_called_once()
    assert asr.call_args.args[0] == str(audio_file)
    snapshot = worker_cache.get_cache_strict("youtube", VIDEO_ID, use_speaker_recognition=False)
    assert snapshot["transcript_data"] == "Original audio transcript"
    assert snapshot["transcript_meta"]["source"] == "asr_capswriter"
    assert snapshot["transcript_meta"]["has_capswriter_signature"] is True


@pytest.mark.parametrize("server_reason", ["server_selected_original", None])
def test_server_provenance_is_published_and_read(server_reason, worker_cache, api_payload, make_downloader, monkeypatch):
    track = api_payload["files"]["transcript"]
    if server_reason is None:
        del track["decision_reason"]
        del track["is_auto"]
        track["language"] = "a.en-orig"
    else:
        track["decision_reason"] = server_reason
    downloader = make_downloader(server=True)
    client = downloader._youtube_api_client
    client.session.get = Mock(return_value=response({"video_info": api_payload["video_info"]}))
    client.session.post = Mock(return_value=response(api_payload))
    get = Mock(return_value=response(SRT))
    monkeypatch.setattr("video_transcript_api.downloaders.youtube_api_client.requests.get", get)
    monkeypatch.setattr(transcription, "create_downloader", lambda _url: downloader)
    task = worker_cache.create_task(URL, platform="youtube", media_id=VIDEO_ID)

    assert transcription.process_transcription(task["task_id"], URL)["status"] == "success"
    client.session.post.assert_called_once_with(f"{BASE_URL}/api/v1/tasks", timeout=30, json={
        "video_url": URL, "include_audio": False, "include_transcript": True, "priority": "urgent",
    })
    get.assert_called_once_with(f"{BASE_URL}/api/v1/files/a2345678-1234-4123-8123-123456789012.srt", timeout=60)
    assert client.fetch_video_info(VIDEO_ID).video_info.audio_language == "en-US"

    snapshot = worker_cache.get_cache_strict("youtube", VIDEO_ID, use_speaker_recognition=False)
    expected = {"source": "youtube_subtitle", "subtitle_lan": "en", "subtitle_is_ai": server_reason is None,
                "subtitle_decision_reason": server_reason or "audio_language_match", "audio_language": "en-GB"}
    segments = [{"start_time": 0.0, "end_time": 1.0, "text": "Provider caption"}]
    sidecar = worker_cache.cache_dir / snapshot["files_loc"] / "transcript_capswriter.json"
    assert json.loads(sidecar.read_bytes()) == {**expected, "segments": segments}
    assert snapshot["transcript_meta"] == {**expected, "has_capswriter_signature": False}
    assert snapshot["segments"] == segments

    cached_hit = Mock(return_value={"branch": "hit"})
    monkeypatch.setattr(transcription, "_try_handle_cache_hit", cached_hit)
    second_task = worker_cache.create_task(URL, platform="youtube", media_id=VIDEO_ID)
    assert transcription.process_transcription(second_task["task_id"], URL) == {"branch": "hit"}
    cached_hit.assert_called_once()
    assert client.session.post.call_count == get.call_count == 1


def test_server_subtitle_uses_video_language_if_track_language_evidence_is_absent(make_downloader, api_payload):
    downloader = make_downloader(server=True)
    client = downloader._youtube_api_client
    del api_payload["files"]["transcript"]["audio_language"]
    client.session.post = Mock(return_value=response(api_payload))
    client.download_content = Mock(return_value=SRT.decode())

    result = downloader.get_subtitle_result(URL)

    assert result.metadata == {"source": "youtube_subtitle", "subtitle_lan": "en", "subtitle_is_ai": False,
                               "subtitle_decision_reason": "audio_language_match", "audio_language": "en-US"}


@pytest.mark.parametrize("policy,offers_transcript,transcript_change,title", [
    ("manual_only", True, {"is_auto": True}, None),
    ("manual_only", True, {}, None),
    ("manual_only", True, {"is_auto": False, "language": "a.en"}, None),
    ("manual_only", True, {"is_auto": False, "language": "en-orig"}, None),
    ("manual_only", True, {"is_auto": False, "language": "A.EN"}, None),
    ("manual_only", True, {"is_auto": False, "language": "en-ORIG"}, None),
    ("off", False, {}, None),
    ("original_only", False, {}, None),
    ("original_only", True, {"is_auto": True, "audio_language": None}, "Recetas faciles para todos"),
    ("original_only", True, {"language": "fr"}, None),
    ("original_only", True, {"audio_language": None, "language": "fr"}, "How the story began"),
    ("original_only", True, {"is_auto": False, "is_translated": True}, None),
    ("original_only", True, {"is_auto": False, "url": "/api/v1/files/translation.srt?tlang=en"}, None),
])
def test_server_audio_request_modes(policy, offers_transcript, transcript_change, title, make_downloader, api_payload):
    downloader = make_downloader(policy, server=True)
    client = downloader._youtube_api_client
    track = api_payload["files"]["transcript"]
    del track["is_auto"]
    track.update(transcript_change)
    if title is not None:
        api_payload["video_info"].update(title=title, audio_language=None)
    audio_file = {"url": "/api/v1/files/original.m4a", "format": "m4a", "size": 42}
    audio_payload = {**api_payload, "files": {"audio": audio_file, "transcript": None},
                     "result": {"has_transcript": False, "audio_fallback": not offers_transcript and policy != "off"}}
    client.session.post = Mock(side_effect=(
        [response(api_payload), response(audio_payload)] if offers_transcript else [response(audio_payload)]
    ))
    client.download_content = Mock(side_effect=AssertionError("Rejected subtitle was downloaded"))
    client.download_to_local = Mock(return_value="audio.m4a")

    result = downloader.fetch_for_transcription(URL)

    assert result["need_transcription"] is True and result["audio_path"] == "audio.m4a"
    assert result["transcript_metadata"] is None
    client.download_content.assert_not_called()
    client.download_to_local.assert_called_once_with(audio_file["url"], max_bytes=downloader.max_download_bytes)
    modes = [(False, True), (True, False)] if offers_transcript else [(policy == "off", policy != "off")]
    assert client.session.post.call_args_list == [
        call(f"{BASE_URL}/api/v1/tasks", timeout=30, json={"video_url": URL, "include_audio": audio,
                                                          "include_transcript": subtitle, "priority": "urgent"})
        for audio, subtitle in modes
    ]


@pytest.mark.parametrize(
    "platform,policy,sidecar,speaker,expected",
    [
        ("youtube", None, {"source": "youtube_subtitle"}, False, "legacy_miss"),
        ("youtube", None, {"source": []}, False, "legacy_miss"),
        ("youtube", None, {"source": {}}, False, "legacy_miss"),
        ("youtube", None, {"subtitle_decision_reason": []}, False, "legacy_miss"),
        ("youtube", None, None, False, "legacy_miss"),
        ("youtube", None, {"segments": [{"text": "Stored transcript"}]}, False, "legacy_miss"),
        ("youtube", None, {"source": "youtube_subtitle", "subtitle_decision_reason": "script_language_match"}, False, "hit"),
        ("youtube", "off", {"source": "youtube_subtitle", "subtitle_decision_reason": "script_language_match",
                             "subtitle_is_ai": False}, False, "policy_miss"),
        ("youtube", "manual_only", {"source": "youtube_subtitle", "subtitle_decision_reason": "script_language_match",
                                     "subtitle_is_ai": True}, False, "policy_miss"),
        ("youtube", "manual_only", {"source": "youtube_subtitle", "subtitle_decision_reason": "script_language_match"},
         False, "policy_miss"),
        ("youtube", "manual_only", {"source": "youtube_subtitle", "subtitle_decision_reason": "script_language_match",
                                     "subtitle_is_ai": False}, False, "hit"),
        ("youtube", None, {"source": "asr_capswriter", "task_id": "caps", "file_name": "audio.m4a"}, False, "hit"),
        ("youtube", "off", {"source": "asr_capswriter"}, False, "hit"),
        ("youtube", "manual_only", {"source": "asr_capswriter"}, False, "hit"),
        ("youtube", None, {"source": "asr_funasr"}, False, "hit"),
        ("youtube", "off", {"source": "capswriter"}, False, "hit"),
        ("youtube", "manual_only", {"source": "funasr"}, False, "hit"),
        ("youtube", None, {"source": "asr"}, False, "hit"),
        ("youtube", None, {"source": "asr_funasr"}, True, "hit"),
        ("youtube", "off", {"task_id": "caps", "file_name": "audio.m4a"}, False, "hit"),
        ("youtube", "manual_only", {"task_id": "caps", "file_name": "audio.m4a"}, False, "hit"),
        ("youtube", "off", {}, True, "hit"),
        ("youtube", "manual_only", {}, True, "hit"),
        ("bilibili", "off", {"source": "youtube_subtitle"}, False, "hit"),
    ],
)
def test_youtube_cache_admission_is_only_at_new_task_lookup(
    platform, policy, sidecar, speaker, expected, worker_cache, bound_test_runtime, monkeypatch
):
    url, media_id = (URL, VIDEO_ID) if platform == "youtube" else ("https://www.bilibili.com/video/BV1xx411c7mD", "BV1xx411c7mD")
    bound_test_runtime.config["youtube"] = {} if policy is None else {"subtitle_policy": policy}
    body = "Stored transcript"
    original_task = worker_cache.create_task(url, platform=platform, media_id=media_id, use_speaker_recognition=speaker)
    worker_cache.save_cache(platform=platform, url=url, media_id=media_id, use_speaker_recognition=speaker,
                            transcript_data={**sidecar, "segments": [{"text": body, "speaker": "0"}]} if speaker else body,
                            transcript_type="funasr" if speaker else "capswriter", extra_json_data=sidecar)
    worker_cache.update_task_status(original_task["task_id"], "success", platform=platform, media_id=media_id)
    if expected != "hit":
        old_view = ViewTokenResolver(worker_cache).get_view_data_by_token(original_task["view_token"])
        assert old_view["transcript"] == body
        assert old_view["transcript_provenance"] == ("youtube_subtitle" if (sidecar or {}).get("source") else None)

    hit = Mock(return_value={"branch": "hit"})
    miss = Mock(return_value={"branch": expected})
    monkeypatch.setattr(transcription, "_try_handle_cache_hit", hit)
    monkeypatch.setattr(transcription, "create_downloader", Mock())
    monkeypatch.setattr(transcription, "_run_youtube_api_fast_path", lambda **kwargs: None)
    monkeypatch.setattr(transcription, "_run_standard_download_and_asr", miss)
    logs = []
    log_id = transcription.logger.add(lambda msg: logs.append(msg.record["message"]))
    try:
        new_task = worker_cache.create_task(url, platform=platform, media_id=media_id, use_speaker_recognition=speaker)
        assert transcription.process_transcription(new_task["task_id"], url, speaker) == {"branch": expected}
    finally:
        transcription.logger.remove(log_id)
    if expected == "hit":
        hit.assert_called_once()
        miss.assert_not_called()
    else:
        hit.assert_not_called()
        miss.assert_called_once()
    matching = [message for message in logs if "YOUTUBE-LEGACY-SUBTITLE-CACHE-MISS" in message]
    assert matching == ([f"YOUTUBE-LEGACY-SUBTITLE-CACHE-MISS task_id={new_task['task_id']} media_id={media_id} "
                         "use_speaker_recognition=False"] if expected == "legacy_miss" else [])
