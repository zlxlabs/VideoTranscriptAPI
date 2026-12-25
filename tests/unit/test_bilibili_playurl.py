"""Pure-Python Bilibili WBI playurl and bounded Range download tests.

No test performs real network I/O except the local slow-drip server fixture.
Console output is ASCII-only English.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from loguru import logger as loguru_logger

from video_transcript_api.downloaders import bilibili_wbi
from video_transcript_api.downloaders.bilibili import (
    BilibiliDownloader,
    audio_duration_accepted,
)
from video_transcript_api.downloaders.bilibili_playurl import (
    PLAYURL_URL,
    AudioCandidatesExhausted,
    BilibiliPlayurlError,
    build_audio_plan,
    download_audio,
    fetch_playurl,
)
from video_transcript_api.downloaders.bilibili_wbi import (
    fetch_json_with_deadline,
    fetch_wbi_keys,
    reset_wbi_shared_state,
)
from video_transcript_api.utils.outbound_request_policy import (
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadSizeLimitExceeded,
)


BV_ID = "BV1AoEg6SEW4"
TEST_BUVID3 = "anon-test-buvid3"
URL = f"https://www.bilibili.com/video/{BV_ID}"
P2_URL = f"{URL}?p=2"
SECRET_COOKIE = "SESSDATA=SECRET_SESSDATA_VALUE; other=keep-private"


class FakeResponse:
    def __init__(self, status_code, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size=65536):
        for index in range(0, len(self._body), chunk_size):
            yield self._body[index:index + chunk_size]

    def close(self):
        self.closed = True


def _range_server(payloads, *, failures=None, overrides=None):
    """Build a fake managed_request serving bounded Range responses."""
    calls = []
    failure_queues = {
        url: list(queue) for url, queue in (failures or {}).items()
    }

    def request(method, url, **kwargs):
        headers = kwargs.get("headers") or {}
        calls.append({"method": method, "url": url, "headers": dict(headers), "kwargs": kwargs})
        queue = failure_queues.get(url)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return FakeResponse(item)
        override = (overrides or {}).get(url)
        if override is not None:
            return FakeResponse(*override)
        payload = payloads[url]
        range_header = headers.get("Range")
        if not range_header:
            return FakeResponse(
                200, payload, {"Content-Length": str(len(payload))}
            )
        start_text, end_text = range_header.split("=", 1)[1].split("-", 1)
        start = int(start_text)
        requested_end = int(end_text)
        total = len(payload)
        end = min(requested_end, total - 1)
        body = payload[start:end + 1]
        return FakeResponse(
            206,
            body,
            {
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(body)),
            },
        )

    return request, calls


class _TempManager:
    def __init__(self, root):
        self.root = Path(root)
        self.final_files = 0

    def create_temp_file(self, suffix=""):
        self.final_files += 1
        return self.root / f"final_{self.final_files}{suffix}"

    def untrack_file(self, path):
        return None


def _make_downloader(tmp_path, config=None):
    cfg = {"tikhub": {"api_key": "test_key"}}
    if config:
        cfg.update(config)
    with patch(
        "video_transcript_api.downloaders.base.load_config", return_value=cfg
    ):
        downloader = BilibiliDownloader()
    downloader.config = cfg
    downloader.temp_manager = _TempManager(tmp_path)
    return downloader


def _capture_warnings():
    lines = []
    sink_id = loguru_logger.add(
        lambda message: lines.append(str(message)), level="WARNING"
    )
    return lines, sink_id


def _dash_data(*urls):
    return {
        "timelength": 60000,
        "dash": {
            "audio": [
                {
                    "id": 30216,
                    "bandwidth": 64000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": urls[0],
                    "backupUrl": list(urls[1:]),
                }
            ]
        },
    }


def _assert_no_temp_leftovers(directory: Path):
    leftovers = [
        path.name for path in directory.iterdir()
        if path.name.startswith(".bilibili-")
    ]
    assert leftovers == []


def test_build_audio_plan_selects_normal_aac_by_bandwidth_and_orders_candidates():
    data = {
        "dash": {
            "audio": [
                {
                    "id": 30250,
                    "bandwidth": 1000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": "https://lossless.example/a.m4a",
                },
                {
                    "id": 30251,
                    "bandwidth": 2000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": "https://dolby.example/a.m4a",
                },
                {
                    "id": 30232,
                    "bandwidth": 3000,
                    "codecs": "ec-3",
                    "baseUrl": "https://eac3.example/a.m4a",
                },
                {
                    "id": 30280,
                    "bandwidth": 192000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": "https://mcdn.example/pcdn-base.m4a",
                    "backupUrl": [
                        "https://upos-official.example/official.m4a",
                        "https://szbdyd.example/pcdn-backup.m4a",
                    ],
                },
                {
                    "id": 30216,
                    "bandwidth": 64000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": "https://upos-low.example/low.m4a",
                    "backupUrl": ["https://upos-low.example/low-backup.m4a"],
                },
            ]
        }
    }

    plan = build_audio_plan(data)

    assert plan.kind == "dash"
    assert plan.tracks == [
        [
            "https://upos-low.example/low.m4a",
            "https://upos-low.example/low-backup.m4a",
        ],
        [
            "https://upos-official.example/official.m4a",
            "https://mcdn.example/pcdn-base.m4a",
            "https://szbdyd.example/pcdn-backup.m4a",
        ],
    ]
    all_urls = [
        url for track in plan.tracks for url in track
    ]
    assert "https://lossless.example/a.m4a" not in all_urls
    assert "https://dolby.example/a.m4a" not in all_urls
    assert "https://eac3.example/a.m4a" not in all_urls


def test_fetch_playurl_uses_fixed_wbi_params_without_try_look_and_anonymous_cookie():
    budget = DownloadBudget(30)
    captured = {}

    def fake_json(url, **kwargs):
        captured.update(url=url, **kwargs)
        return 200, {
            "code": 0,
            "data": {
                "is_preview": 0,
                "dash": {
                    "audio": [
                        {
                            "id": 30216,
                            "bandwidth": 64000,
                            "codecs": "mp4a.40.2",
                            "baseUrl": "https://upos.example/a.m4a",
                        }
                    ]
                },
            },
        }

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=("a" * 32, "b" * 32),
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_json_with_deadline",
        side_effect=fake_json,
    ):
        data = fetch_playurl(
            bvid=BV_ID, cid=222, buvid3=TEST_BUVID3, budget=budget, aid=1234
        )

    assert data["is_preview"] == 0
    assert captured["url"] == PLAYURL_URL
    params = captured["params"]
    assert params["bvid"] == BV_ID
    assert params["cid"] == "222"
    assert params["fnval"] == "16"
    assert params["fnver"] == "0"
    assert params["fourk"] == "0"
    assert "try_look" not in params
    assert "wts" in params and "w_rid" in params
    assert captured["budget"] is budget
    assert captured["headers"]["Cookie"] == f"buvid3={TEST_BUVID3}"
    assert "SESSDATA" not in str(captured["headers"])


@pytest.mark.parametrize("preview_value", [1, True, "1"])
def test_fetch_playurl_rejects_preview_only_with_locked_log_code(preview_value):
    lines, sink_id = _capture_warnings()
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
            return_value=("a" * 32, "b" * 32),
        ), patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_json_with_deadline",
            return_value=(
                200,
                {"code": 0, "data": {"is_preview": preview_value, "durl": []}},
            ),
        ):
            with pytest.raises(BilibiliPlayurlError, match="preview_only"):
                fetch_playurl(
                    bvid=BV_ID,
                    cid=222,
                    buvid3=TEST_BUVID3,
                    budget=DownloadBudget(30),
                )
    finally:
        loguru_logger.remove(sink_id)
    assert any(
        "bilibili-playurl-failed stage=playurl reason=preview_only" in line
        for line in lines
    )


@pytest.mark.parametrize(
    ("actual", "expected", "accepted"),
    [
        (1839.488, 1840, True),
        (1842.0, 1840, True),
        (1845.0, 1840, True),
        (1800.0, 1840, False),
        (1.2, 14, False),
        (12.0, 14, True),
        (11.9, 14, False),
        (None, 1840, False),
        (float("nan"), 1840, False),
        (float("inf"), 1840, False),
        (0, 1840, False),
    ],
)
def test_duration_tolerance_is_hard_capped_and_rejects_unknown_actual(
    actual, expected, accepted
):
    assert audio_duration_accepted(actual, expected) is accepted


def test_download_audio_validates_bad_media_and_short_duration_inside_candidate_loop(
    tmp_path, monkeypatch
):
    downloader = _make_downloader(tmp_path)
    urls = [
        "https://cdn.example/bad-media.m4a",
        "https://cdn.example/short.m4a",
        "https://cdn.example/good.m4a",
    ]
    payloads = {
        urls[0]: b"bad-media",
        urls[1]: b"short-audio",
        urls[2]: b"good-audio",
    }
    server, _calls = _range_server(payloads)
    target = tmp_path / "publish.m4a"
    validator_calls = []

    def fake_validate_media(file_path):
        if str(file_path).startswith(str(target)):
            raise AssertionError("validator must run before publish")
        content = Path(file_path).read_bytes()
        validator_calls.append(content)
        if content == b"bad-media":
            downloader.last_media_duration = None
            return False
        if content == b"short-audio":
            downloader.last_media_duration = 1.2
            return True
        downloader.last_media_duration = 1839.488
        return True

    monkeypatch.setattr(downloader, "_validate_media_file", fake_validate_media)
    plan = build_audio_plan(_dash_data(*urls))
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        download_audio(
            plan,
            bvid=BV_ID,
            budget=DownloadBudget(30),
            max_bytes=1024 * 1024,
            target_path=str(target),
            validator=downloader._validate_audio_candidate,
            expected_duration=1840,
        )

    assert validator_calls == [b"bad-media", b"short-audio", b"good-audio"]
    assert target.read_bytes() == b"good-audio"
    assert downloader.last_media_duration == 1839.488
    _assert_no_temp_leftovers(tmp_path)


def test_download_audio_switches_on_403_and_567_without_sending_cookie(tmp_path):
    urls = [
        "https://pcdn.example/forbidden.m3u8",
        "https://pcdn.example/blocked.m3u8",
        "https://upos.example/ok.m4a",
    ]
    server, calls = _range_server(
        {urls[2]: b"audio"},
        failures={urls[0]: [403], urls[1]: [567]},
    )
    plan = build_audio_plan(_dash_data(*urls))
    target = tmp_path / "out.m4a"
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        download_audio(
            plan,
            bvid=BV_ID,
            budget=DownloadBudget(30),
            max_bytes=1024 * 1024,
            target_path=str(target),
            validator=lambda path, expected: True,
            expected_duration=60,
        )

    assert target.read_bytes() == b"audio"
    assert [call["url"] for call in calls] == urls
    for call in calls:
        headers = call["headers"]
        assert "Cookie" not in headers
        assert "SESSDATA" not in str(headers)
        assert headers["Referer"] == f"https://www.bilibili.com/video/{BV_ID}"
        assert "Chrome/" in headers["User-Agent"]
        assert headers["Range"].startswith("bytes=")


def test_download_audio_marks_all_403_and_567_failures_refreshable(tmp_path):
    urls = [
        "https://pcdn.example/a.m3u8",
        "https://pcdn.example/b.m3u8",
    ]
    server, _calls = _range_server(
        {},
        failures={urls[0]: [403], urls[1]: [567]},
    )
    plan = build_audio_plan(_dash_data(*urls))
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        with pytest.raises(AudioCandidatesExhausted) as exc_info:
            download_audio(
                plan,
                bvid=BV_ID,
                budget=DownloadBudget(30),
                max_bytes=1024 * 1024,
                target_path=str(tmp_path / "out.m4a"),
                validator=lambda path, expected: True,
            )
    assert exc_info.value.refreshable is True

    server_mixed, _calls = _range_server(
        {},
        failures={urls[0]: [403], urls[1]: [404]},
    )
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server_mixed,
    ):
        with pytest.raises(AudioCandidatesExhausted) as mixed_exc:
            download_audio(
                plan,
                bvid=BV_ID,
                budget=DownloadBudget(30),
                max_bytes=1024 * 1024,
                target_path=str(tmp_path / "out.m4a"),
                validator=lambda path, expected: True,
            )
    assert mixed_exc.value.refreshable is False


def test_playurl_refreshes_once_when_all_candidates_return_403(tmp_path, monkeypatch):
    downloader = _make_downloader(tmp_path)
    metadata = {
        "aid": 1234,
        "title": "Refresh title",
        "author": "Refresh author",
        "pages": [{"page": 1, "cid": 111, "duration": 120}],
    }
    monkeypatch.setattr(
        downloader, "_fetch_bilibili_official_metadata", Mock(return_value=metadata)
    )
    monkeypatch.setattr(
        downloader,
        "_validate_media_file",
        lambda path: (
            setattr(downloader, "last_media_duration", 119.8) or True
        ),
    )
    first_url = "https://pcdn.example/first.m3u8"
    second_url = "https://upos.example/second.m4a"
    server, calls = _range_server(
        {second_url: b"fresh-audio"},
        failures={first_url: [403, 403]},
    )
    playurl = Mock(side_effect=[_dash_data(first_url), _dash_data(second_url)])

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl", playurl
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        info = downloader.get_download_info(URL)

    assert playurl.call_count == 2
    assert playurl.call_args_list[0].kwargs["budget"] is playurl.call_args_list[1].kwargs["budget"]
    assert [call["url"] for call in calls] == [first_url, second_url]
    assert info.downloaded is True
    assert Path(info.local_file).read_bytes() == b"fresh-audio"
    assert downloader.last_media_duration == 119.8


def test_playurl_refresh_is_attempted_only_once_when_403_persists(tmp_path, monkeypatch):
    downloader = _make_downloader(tmp_path)
    metadata = {
        "aid": 1234,
        "title": "Persistent 403",
        "author": "Author",
        "pages": [{"page": 1, "cid": 111, "duration": 120}],
    }
    monkeypatch.setattr(
        downloader, "_fetch_bilibili_official_metadata", Mock(return_value=metadata)
    )
    first_url = "https://pcdn.example/always-forbidden.m3u8"
    server, _calls = _range_server({}, failures={first_url: [403, 403, 403]})
    playurl = Mock(side_effect=[_dash_data(first_url), _dash_data(first_url)])

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl", playurl
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        with pytest.raises(BilibiliPlayurlError, match="candidates_exhausted"):
            downloader.get_download_info(URL)

    assert playurl.call_count == 2
    _assert_no_temp_leftovers(tmp_path)


def test_download_path_keeps_sessdata_out_of_playurl_cdn_headers_and_logs(
    tmp_path, monkeypatch
):
    downloader = _make_downloader(
        tmp_path,
        {"bbdown": {"bilibili_cookie": SECRET_COOKIE, "cookiecloud": {"enabled": True}}},
    )
    metadata = {
        "aid": 1234,
        "title": "Anonymous title",
        "author": "Anonymous author",
        "pages": [{"page": 1, "cid": 111, "duration": 10}],
    }
    monkeypatch.setattr(
        downloader, "_fetch_bilibili_official_metadata", Mock(return_value=metadata)
    )
    monkeypatch.setattr(
        downloader,
        "_validate_media_file",
        lambda path: (
            setattr(downloader, "last_media_duration", 10.0) or True
        ),
    )
    audio_url = "https://upos.example/anonymous.m4a"
    server, cdn_calls = _range_server({audio_url: b"audio-bytes"})
    api_calls = []

    def fake_json(url, **kwargs):
        api_calls.append(kwargs)
        return 200, {"code": 0, "data": _dash_data(audio_url)}

    lines, sink_id = _capture_warnings()
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
            return_value=("a" * 32, "b" * 32),
        ) as keys, patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_json_with_deadline",
            side_effect=fake_json,
        ), patch(
            "video_transcript_api.downloaders.bilibili_playurl.managed_request",
            side_effect=server,
        ), patch(
            "video_transcript_api.downloaders.bilibili_cookie.get_cookiecloud_client",
            side_effect=AssertionError("CookieCloud must not gate audio download"),
        ):
            info = downloader.get_download_info(URL)
    finally:
        loguru_logger.remove(sink_id)

    assert info.downloaded is True
    assert keys.call_args.kwargs["budget"] is not None
    assert "SECRET_SESSDATA_VALUE" not in str(keys.call_args)
    for call in api_calls:
        assert call["headers"]["Cookie"] == f"buvid3={downloader._buvid3}"
        assert "SECRET_SESSDATA_VALUE" not in str(call["headers"])
    for call in cdn_calls:
        assert "Cookie" not in call["headers"]
        assert "SECRET_SESSDATA_VALUE" not in str(call["headers"])
    assert "SECRET_SESSDATA_VALUE" not in "".join(lines)


def test_range_content_range_mismatch_switches_to_next_candidate(tmp_path):
    bad_url = "https://cdn.example/bad-range.m4a"
    good_url = "https://cdn.example/good-range.m4a"
    payload = b"0123456789"
    server, calls = _range_server(
        {good_url: payload},
        overrides={
            bad_url: (
                206,
                b"0123",
                {"Content-Range": "bytes 0-3/10", "Content-Length": "4"},
            )
        },
    )
    plan = build_audio_plan(_dash_data(bad_url, good_url))
    target = tmp_path / "out.m4a"
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        download_audio(
            plan,
            bvid=BV_ID,
            budget=DownloadBudget(30),
            max_bytes=1024 * 1024,
            target_path=str(target),
            validator=lambda path, expected: True,
        )

    assert target.read_bytes() == payload
    assert [call["url"] for call in calls] == [bad_url, good_url]
    assert calls[0]["headers"]["Range"] == f"bytes=0-{4 * 1024 * 1024 - 1}"


def test_range_200_first_chunk_respects_byte_limit_without_reading(tmp_path):
    url = "https://cdn.example/ignores-range.m4a"
    server, _calls = _range_server(
        {},
        overrides={
            url: (200, b"x" * 16, {"Content-Length": "16"}),
        },
    )
    plan = build_audio_plan(_dash_data(url))
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        with pytest.raises(DownloadSizeLimitExceeded):
            download_audio(
                plan,
                bvid=BV_ID,
                budget=DownloadBudget(30),
                max_bytes=8,
                target_path=str(tmp_path / "out.m4a"),
                validator=lambda path, expected: True,
            )
    _assert_no_temp_leftovers(tmp_path)


def test_range_200_first_chunk_within_limit_is_accepted(tmp_path):
    url = "https://cdn.example/ignores-range-ok.m4a"
    server, calls = _range_server(
        {},
        overrides={url: (200, b"audio-bytes", {"Content-Length": "11"})},
    )
    plan = build_audio_plan(_dash_data(url))
    target = tmp_path / "out.m4a"
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        download_audio(
            plan,
            bvid=BV_ID,
            budget=DownloadBudget(30),
            max_bytes=1024,
            target_path=str(target),
            validator=lambda path, expected: True,
        )
    assert target.read_bytes() == b"audio-bytes"
    assert len(calls) == 1


def test_durl_multi_segment_merges_in_order_and_falls_back_per_segment(tmp_path):
    s0 = "https://cdn.example/seg0.m4a"
    s0_backup = "https://cdn.example/seg0-backup.m4a"
    s1 = "https://cdn.example/seg1.m4a"
    s1_backup = "https://cdn.example/seg1-backup.m4a"
    s2 = "https://cdn.example/seg2.m4a"
    s2_backup = "https://cdn.example/seg2-backup.m4a"
    data = {
        "timelength": 90000,
        "durl": [
            {"url": s0, "backup_url": [s0_backup], "length": 30000},
            {"url": s1, "backup_url": [s1_backup], "length": 30000},
            {"url": s2, "backup_url": [s2_backup], "length": 30000},
        ],
    }
    plan = build_audio_plan(data)
    assert plan.kind == "durl"
    assert plan.segments == [[s0, s0_backup], [s1, s1_backup], [s2, s2_backup]]
    server, _calls = _range_server(
        {s0: b"AAA", s1_backup: b"BBB", s2: b"CCC"},
        failures={s1: [403]},
    )
    target = tmp_path / "out.m4a"
    validated = []
    concat_state = {}

    def validator(path, expected_duration):
        content = Path(path).read_bytes()
        validated.append((content, expected_duration))
        return True

    def fake_ffmpeg(command, **kwargs):
        list_path = command[command.index("-i") + 1]
        entries = [
            line[len("file '"):-1]
            for line in Path(list_path).read_text(encoding="utf-8").splitlines()
        ]
        concat_state["entries"] = entries
        concat_state["contents"] = [
            Path(entry).read_bytes() for entry in entries
        ]
        Path(command[-1]).write_bytes(b"AAABBBCCC")
        return SimpleNamespace(returncode=0)

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        download_audio(
            plan,
            bvid=BV_ID,
            budget=DownloadBudget(30),
            max_bytes=1024 * 1024,
            target_path=str(target),
            validator=validator,
            expected_duration=90,
            ffmpeg_runner=fake_ffmpeg,
        )

    assert target.read_bytes() == b"AAABBBCCC"
    assert validated[0] == (b"AAA", 30.0)
    assert validated[1] == (b"BBB", 30.0)
    assert validated[2] == (b"CCC", 30.0)
    assert validated[3] == (b"AAABBBCCC", 90)
    assert len(concat_state["entries"]) == 3
    assert concat_state["contents"] == [b"AAA", b"BBB", b"CCC"]
    assert all(entry.endswith(".part") for entry in concat_state["entries"])
    _assert_no_temp_leftovers(tmp_path)


def test_durl_missing_segment_cleans_all_segments_and_target(tmp_path):
    s0 = "https://cdn.example/seg0.m4a"
    s1 = "https://cdn.example/seg1.m4a"
    s1_backup = "https://cdn.example/seg1-backup.m4a"
    data = {
        "timelength": 60000,
        "durl": [
            {"url": s0, "backup_url": [], "length": 30000},
            {"url": s1, "backup_url": [s1_backup], "length": 30000},
        ],
    }
    plan = build_audio_plan(data)
    server, _calls = _range_server(
        {s0: b"AAA"},
        failures={s1: [403], s1_backup: [404]},
    )
    target = tmp_path / "out.m4a"
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        with pytest.raises(AudioCandidatesExhausted):
            download_audio(
                plan,
                bvid=BV_ID,
                budget=DownloadBudget(30),
                max_bytes=1024 * 1024,
                target_path=str(target),
                validator=lambda path, expected: True,
                ffmpeg_runner=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("concat must not run")
                ),
            )
    assert not target.exists()
    _assert_no_temp_leftovers(tmp_path)


def test_durl_cumulative_bytes_limit_is_shared_across_segments(tmp_path):
    s0 = "https://cdn.example/seg0.m4a"
    s1 = "https://cdn.example/seg1.m4a"
    data = {
        "timelength": 60000,
        "durl": [
            {"url": s0, "backup_url": [], "length": 30000},
            {"url": s1, "backup_url": [], "length": 30000},
        ],
    }
    plan = build_audio_plan(data)
    server, _calls = _range_server({s0: b"AAA", s1: b"BBB"})
    target = tmp_path / "out.m4a"
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=server,
    ):
        with pytest.raises(DownloadSizeLimitExceeded):
            download_audio(
                plan,
                bvid=BV_ID,
                budget=DownloadBudget(30),
                max_bytes=5,
                target_path=str(target),
                validator=lambda path, expected: True,
                ffmpeg_runner=lambda *a, **k: SimpleNamespace(returncode=0),
            )
    assert not target.exists()
    _assert_no_temp_leftovers(tmp_path)


class _SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "1000000")
        self.end_headers()
        try:
            for _ in range(200):
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def log_message(self, format, *args):
        return


def _start_slow_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}/slow.json"


def test_slow_drip_response_hits_absolute_deadline_for_playurl_and_wbi_keys():
    server, slow_url = _start_slow_server()
    try:
        start = time.monotonic()
        with pytest.raises(DownloadDeadlineExceeded):
            fetch_json_with_deadline(
                slow_url,
                budget=DownloadBudget(0.35),
                source="test-slow-playurl",
            )
        assert time.monotonic() - start < 2.0

        reset_wbi_shared_state()
        start = time.monotonic()
        with patch("video_transcript_api.downloaders.bilibili_wbi.NAV_URL", slow_url):
            with pytest.raises(DownloadDeadlineExceeded):
                fetch_wbi_keys({"User-Agent": "test"}, budget=DownloadBudget(0.35))
        assert time.monotonic() - start < 2.0
    finally:
        reset_wbi_shared_state()
        server.shutdown()
        server.server_close()


def test_bbdown_binary_and_docker_base_dependency_are_removed():
    root = Path(__file__).resolve().parents[2]
    assert not (root / "BBDown").exists()
    dockerfile = (root / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "BBDOWN_FROM" not in dockerfile
    assert "FROM ${BBDOWN_FROM}" not in dockerfile
    assert "COPY --from=bbdown" not in dockerfile
    assert "unzip" not in dockerfile
    root_ignore = (root / ".dockerignore").read_text(encoding="utf-8")
    docker_ignore = (root / "docker" / ".dockerignore").read_text(encoding="utf-8")
    assert root_ignore == docker_ignore
    assert "!src/video_transcript_api/downloaders/bilibili_playurl.py" in root_ignore
