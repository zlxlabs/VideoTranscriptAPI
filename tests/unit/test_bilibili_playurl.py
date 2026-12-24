"""Pure-Python Bilibili WBI playurl selection and bounded Range download tests.

No test performs real network I/O or spawns external binaries. Console output
is ASCII-only English.
"""

import functools
import inspect
import json
import os
import tempfile
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from loguru import logger as loguru_logger

import video_transcript_api.downloaders.bilibili as bilibili_module
from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.bilibili_playurl import (
    PLAYURL_URL,
    RANGE_CHUNK_BYTES,
    BilibiliPlayurlError,
    download_audio,
    fetch_playurl,
    is_duration_mismatch,
    probe_audio_duration,
    ordered_candidate_urls,
    select_audio_tracks,
)
from video_transcript_api.downloaders.bilibili_wbi import (
    NAV_URL,
    reset_wbi_key_cache,
)
from video_transcript_api.utils.outbound_request_policy import (
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadSizeLimitExceeded,
    OutboundRequestRejected,
)


BV_ID = "BV1AoEg6SEW4"
URL = f"https://www.bilibili.com/video/{BV_ID}?p=2"
_API_KEYS = ("a" * 32, "b" * 32)


@contextmanager
def _captured_warnings():
    lines = []
    sink = loguru_logger.add(
        lambda message: lines.append(str(message)), level="WARNING"
    )
    try:
        yield lines
    finally:
        loguru_logger.remove(sink)


def _api_response(payload):
    response = Mock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.iter_content.return_value = iter([json.dumps(payload).encode()])
    response.close = Mock()
    return response


def _nav_response():
    return _api_response({
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/" + "a" * 32 + ".png",
                "sub_url": "https://i0.hdslb.com/" + "b" * 32 + ".png",
            }
        },
    })


def _budget():
    return DownloadBudget(seconds=60)


@functools.lru_cache(maxsize=None)
def _real_audio(*ffmpeg_args):
    """Bytes of a tiny real media file produced by the image's ffmpeg."""
    with tempfile.TemporaryDirectory() as workdir:
        target = os.path.join(workdir, "sample.mp4")
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
             "sine=frequency=440:duration=2", *ffmpeg_args, target],
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")[-300:]
        with open(target, "rb") as handle:
            return handle.read()


def _cdn_response(status, *, headers=None, chunks=()):
    response = Mock()
    response.status_code = status
    response.headers = headers or {}
    response.iter_content.return_value = iter(list(chunks))
    response.close = Mock()
    return response


def _dash_payload(*tracks, durl=None):
    data = {}
    if tracks:
        data["dash"] = {"audio": list(tracks)}
    if durl is not None:
        data["durl"] = durl
    return data


def _track(track_id, bandwidth, *urls, codecs="mp4a.40.2"):
    return {
        "id": track_id,
        "bandwidth": bandwidth,
        "codecs": codecs,
        "baseUrl": urls[0],
        "backupUrl": list(urls[1:]),
    }


def _playurl_ok(data):
    return _api_response({"code": 0, "message": "0", "data": data})


def _download_kwargs(tmp_path, **overrides):
    kwargs = {
        "bvid": BV_ID,
        "aid": 1234,
        "cid": 22,
        "sessdata": None,
        "buvid3": "anon-buvid3",
        "dest_path": str(tmp_path / "audio.m4a"),
        "max_bytes": 1024 * 1024,
        "budget": DownloadBudget(seconds=60),
    }
    kwargs.update(overrides)
    return kwargs


# ---------------------------------------------------------------------------
# playurl request + audio track selection
# ---------------------------------------------------------------------------

def test_playurl_request_uses_wbi_signature_and_public_params():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({"dash": {"audio": []}}),
    ) as get:
        data = fetch_playurl(BV_ID, 1234, 22, sessdata=None, buvid3="anon-buvid3", budget=_budget())

    assert data == {"dash": {"audio": []}}
    request = get.call_args
    assert request.args[0] == PLAYURL_URL
    params = request.kwargs["params"]
    assert params["aid"] == "1234"
    assert params["bvid"] == BV_ID
    assert params["cid"] == "22"
    assert params["fnval"] == "16"
    assert params["fnver"] == "0"
    assert params["fourk"] == "0"
    assert "try_look" not in params
    assert set(params) == {
        "aid", "bvid", "cid", "fnval", "fnver", "fourk", "wts", "w_rid"
    }
    assert params["wts"] and params["w_rid"]
    assert request.kwargs["headers"]["Cookie"] == "buvid3=anon-buvid3"
    assert request.kwargs["stream"] is True
    assert request.kwargs["timeout"] == pytest.approx((30.0, 60.0), abs=0.01)


def test_fetch_playurl_with_budget_redraws_timeout_before_each_request():
    class _FakeBudget:
        def __init__(self):
            self.calls = 0

        def ensure(self, source="http"):
            return None

        def request_timeout(self, source="http"):
            self.calls += 1
            return (float(self.calls), float(self.calls))

    budget = _FakeBudget()
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ) as keys, patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({"dash": {"audio": []}}),
    ) as get:
        fetch_playurl(BV_ID, 1234, 22, buvid3="anon", budget=budget)

    assert keys.call_args.kwargs["budget"] is budget
    assert get.call_args.kwargs["timeout"] == (1.0, 1.0)
    assert get.call_args.kwargs["stream"] is True
    assert budget.calls == 1


def test_playurl_request_sends_sessdata_only_when_configured():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({}),
    ) as get:
        fetch_playurl(BV_ID, 1234, 22, sessdata="session-value", buvid3="anon", budget=_budget())

    assert get.call_args.kwargs["headers"]["Cookie"] == (
        "SESSDATA=session-value; buvid3=anon"
    )


def test_playurl_nonzero_code_raises_and_logs_failure_token():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_api_response({"code": -404, "message": "nope"}),
    ), _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="bilibili-playurl-failed"):
            fetch_playurl(BV_ID, 1234, 22, buvid3="anon", budget=_budget())

    logs = "".join(lines)
    assert "bilibili-playurl-failed" in logs
    assert "code=-404" in logs


def test_dash_audio_selection_sorts_bandwidth_and_skips_lossless_dolby():
    data = _dash_payload(
        _track(30280, 192000, "https://upos.example/192.m4s"),
        _track(30250, 1000, "https://upos.example/dolby.m4s", codecs="ec-3"),
        _track(30216, 64000, "https://upos.example/64.m4s"),
        _track(30251, 2000, "https://upos.example/flac.m4s", codecs="fLaC"),
        _track(30232, 132000, "https://upos.example/132.m4s"),
    )

    selected = select_audio_tracks(data)

    assert [track["id"] for track in selected] == [30216, 30232, 30280]
    assert selected[0]["urls"] == ["https://upos.example/64.m4s"]


def test_durl_fallback_used_when_dash_missing():
    data = {
        "durl": [
            {
                "url": "https://cdn.example/audio.m4a?sig=one",
                "backup_url": ["https://backup.example/audio.m4a?sig=two"],
            }
        ]
    }

    selected = select_audio_tracks(data)

    assert selected == [
        {
            "id": None,
            "bandwidth": 0,
            "segments": [
                [
                    "https://cdn.example/audio.m4a?sig=one",
                    "https://backup.example/audio.m4a?sig=two",
                ]
            ],
        }
    ]


def test_candidate_urls_keep_urls_verbatim_and_order_official_before_pcdn():
    official = "https://upos-sz-mirrorcos.bilivideo.com/x.m4s?sign=official"
    mcdn = "https://xy.mcdn.bilivideo.cn/x.m4s?sign=mcdn"
    szbdyd = "https://cd.szbdyd.com/x.m4s?sign=szbdyd"
    track = {"id": 30216, "bandwidth": 64000, "urls": [mcdn, szbdyd, official]}

    ordered = ordered_candidate_urls(track)

    assert ordered == [official, mcdn, szbdyd]
    assert set(ordered) == {official, mcdn, szbdyd}


# ---------------------------------------------------------------------------
# Bounded Range download
# ---------------------------------------------------------------------------

def test_range_206_chunks_are_assembled_and_only_published_when_complete(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.RANGE_CHUNK_BYTES", 8
    )
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.DOWNLOAD_CHUNK_SIZE", 4
    )
    content = b"0123456789abcdefghij"
    url = "https://upos-sz-mirrorcos.bilivideo.com/a.m4s?sign=ok"
    responses = [
        _cdn_response(206, headers={"Content-Range": "bytes 0-7/20"}, chunks=[content[0:8]]),
        _cdn_response(206, headers={"Content-Range": "bytes 8-15/20"}, chunks=[content[8:16]]),
        _cdn_response(206, headers={"Content-Range": "bytes 16-19/20"}, chunks=[content[16:20]]),
    ]
    payload = _dash_payload(_track(30216, 64000, url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=responses,
    ) as managed:
        written = download_audio(**_download_kwargs(tmp_path))

    dest = tmp_path / "audio.m4a"
    assert written == len(content)
    assert dest.read_bytes() == content
    assert managed.call_count == 3
    ranges = [entry.kwargs["headers"]["Range"] for entry in managed.call_args_list]
    assert ranges == ["bytes=0-7", "bytes=8-15", "bytes=16-19"]
    for entry in managed.call_args_list:
        headers = entry.kwargs["headers"]
        assert headers["Referer"] == f"https://www.bilibili.com/video/{BV_ID}"
        assert "Cookie" not in headers
        assert "SESSDATA" not in str(headers)
    assert list(tmp_path.glob(".bilibili-*")) == []


def test_content_range_bad_offset_rejects_candidate_and_switches(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.RANGE_CHUNK_BYTES", 8
    )
    bad_url = "https://official.example/a.m4s?sign=one"
    good_url = "https://backup.example/a.m4s?sign=two"
    content = b"0123456789abcdef"
    responses = [
        _cdn_response(206, headers={"Content-Range": "bytes 1-8/16"}, chunks=[content[:8]]),
        _cdn_response(200, headers={"Content-Length": "16"}, chunks=[content]),
    ]
    payload = _dash_payload(_track(30216, 64000, bad_url, good_url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=responses,
    ) as managed, _captured_warnings() as lines:
        written = download_audio(**_download_kwargs(tmp_path))

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert managed.call_count == 2
    assert managed.call_args_list[0].args[1] == bad_url
    assert managed.call_args_list[1].args[1] == good_url
    assert any("reason=range_gap" in line for line in lines)


def test_total_length_change_rejects_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.RANGE_CHUNK_BYTES", 8
    )
    bad_url = "https://official.example/a.m4s?sign=one"
    good_url = "https://backup.example/a.m4s?sign=two"
    content = b"0123456789abcdef"
    responses = [
        _cdn_response(206, headers={"Content-Range": "bytes 0-7/16"}, chunks=[content[:8]]),
        _cdn_response(206, headers={"Content-Range": "bytes 8-15/20"}, chunks=[content[8:]]),
        _cdn_response(200, headers={"Content-Length": "16"}, chunks=[content]),
    ]
    payload = _dash_payload(_track(30216, 64000, bad_url, good_url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=responses,
    ), _captured_warnings() as lines:
        written = download_audio(**_download_kwargs(tmp_path))

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert any("reason=total_length_changed" in line for line in lines)


def test_chunk_length_mismatch_rejects_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.RANGE_CHUNK_BYTES", 8
    )
    bad_url = "https://official.example/a.m4s?sign=one"
    good_url = "https://backup.example/a.m4s?sign=two"
    content = b"0123456789abcdef"
    responses = [
        _cdn_response(206, headers={"Content-Range": "bytes 0-7/16"}, chunks=[content[:4]]),
        _cdn_response(200, headers={"Content-Length": "16"}, chunks=[content]),
    ]
    payload = _dash_payload(_track(30216, 64000, bad_url, good_url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=responses,
    ), _captured_warnings() as lines:
        download_audio(**_download_kwargs(tmp_path))

    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert any("reason=chunk_length_mismatch" in line for line in lines)


def test_200_first_chunk_writes_full_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "video_transcript_api.downloaders.bilibili_playurl.RANGE_CHUNK_BYTES", 8
    )
    content = b"full-body-bytes!"
    payload = _dash_payload(
        _track(30216, 64000, "https://upos.example/a.m4s?sign=ok")
    )

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(
            200, headers={"Content-Length": str(len(content))}, chunks=[content]
        ),
    ) as managed:
        written = download_audio(**_download_kwargs(tmp_path))

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert managed.call_count == 1
    assert managed.call_args.kwargs["headers"]["Range"] == "bytes=0-7"


def test_size_limit_blocks_oversized_body_without_candidate_fallback(tmp_path):
    content = b"0123456789abcdef"
    payload = _dash_payload(
        _track(30216, 64000, "https://official.example/a", "https://backup.example/b")
    )

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(
            200, headers={"Content-Length": "16"}, chunks=[content]
        ),
    ) as managed:
        with pytest.raises(DownloadSizeLimitExceeded):
            download_audio(**_download_kwargs(tmp_path, max_bytes=8))

    assert managed.call_count == 1
    assert not (tmp_path / "audio.m4a").exists()


@pytest.mark.parametrize(
    ("failure", "log_reason"),
    [
        (OutboundRequestRejected("outbound-request-rejected: private ip"), "outbound_rejected"),
        (_cdn_response(403), "status_403"),
        (_cdn_response(567), "status_567"),
        (requests.ConnectionError("cdn down"), "network_error"),
    ],
    ids=["outbound_rejected", "status_403", "status_567", "connection_error"],
)
def test_candidate_failures_fall_back_to_next_url(tmp_path, failure, log_reason):
    bad_url = "https://mcdn.example/a.m4s?sign=one"
    good_url = "https://upos-sz-mirrorcos.bilivideo.com/a.m4s?sign=two"
    content = b"final-audio"
    payload = _dash_payload(_track(30216, 64000, bad_url, good_url))
    side_effect = [failure, _cdn_response(200, chunks=[content])]

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=side_effect,
    ) as managed, _captured_warnings() as lines:
        written = download_audio(**_download_kwargs(tmp_path))

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert managed.call_count == 2
    assert any(f"reason={log_reason}" in line for line in lines)


def test_all_tracks_403_refetches_playurl_once_within_budget(tmp_path):
    first_url = "https://official.example/one.m4s?sign=one"
    second_url = "https://official.example/two.m4s?sign=two"
    fresh_url = "https://official.example/three.m4s?sign=three"
    content = b"fresh-audio"
    first_payload = _dash_payload(
        _track(30216, 64000, first_url),
        _track(30232, 132000, second_url),
    )
    second_payload = _dash_payload(_track(30216, 64000, fresh_url))
    budget = DownloadBudget(seconds=60)

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        side_effect=[first_payload, second_payload],
    ) as fetch, patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=[
            _cdn_response(403),
            _cdn_response(403),
            _cdn_response(200, chunks=[content]),
        ],
    ) as managed:
        written = download_audio(**_download_kwargs(tmp_path, budget=budget))

    assert written == len(content)
    assert fetch.call_count == 2
    assert managed.call_count == 3
    assert managed.call_args_list[2].args[1] == fresh_url
    assert (tmp_path / "audio.m4a").read_bytes() == content


def test_non_auth_failure_does_not_refetch_playurl_and_logs_token(tmp_path):
    url = "https://official.example/one.m4s?sign=one"
    payload = _dash_payload(_track(30216, 64000, url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ) as fetch, patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=requests.ConnectionError("cdn down"),
    ), _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="bilibili-playurl-failed"):
            download_audio(**_download_kwargs(tmp_path))

    assert fetch.call_count == 1
    logs = "".join(lines)
    assert "bilibili-playurl-failed" in logs
    assert not (tmp_path / "audio.m4a").exists()


def test_empty_track_selection_fails_with_visible_token(tmp_path):
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value={"dash": {"audio": []}},
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request"
    ) as managed, _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="bilibili-playurl-failed"):
            download_audio(**_download_kwargs(tmp_path))

    managed.assert_not_called()
    assert any("bilibili-playurl-failed" in line for line in lines)


@pytest.mark.parametrize("sessdata", [None, "session-value"])
def test_anonymous_download_works_and_cdn_never_carries_sessdata(tmp_path, sessdata):
    content = b"anonymous-audio"
    url = "https://upos-sz-mirrorcos.bilivideo.com/a.m4s?sign=ok"
    payload = _dash_payload(_track(30216, 64000, url))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ) as fetch, patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[content]),
    ) as managed:
        written = download_audio(
            **_download_kwargs(tmp_path, sessdata=sessdata, buvid3="anon-buvid3")
        )

    assert written == len(content)
    assert fetch.call_args.kwargs["sessdata"] == sessdata
    assert fetch.call_args.kwargs["buvid3"] == "anon-buvid3"
    headers = managed.call_args.kwargs["headers"]
    assert "Cookie" not in headers
    assert "SESSDATA" not in str(headers)
    assert "session-value" not in str(headers)


def test_expired_shared_budget_aborts_before_any_request(tmp_path):
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl"
    ) as fetch:
        with pytest.raises(DownloadDeadlineExceeded):
            download_audio(
                **_download_kwargs(tmp_path, budget=DownloadBudget(seconds=0.0))
            )

    fetch.assert_not_called()


def test_range_chunk_size_stays_within_bounded_4_to_8_mib():
    assert 4 * 1024 * 1024 <= RANGE_CHUNK_BYTES <= 8 * 1024 * 1024


# ---------------------------------------------------------------------------
# End-to-end downloader path and BBDown removal
# ---------------------------------------------------------------------------

def _official_view_response():
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "code": 0,
        "message": "0",
        "data": {
            "title": "E2E Title",
            "desc": "desc",
            "owner": {"name": "Author", "mid": 9},
            "duration": 100,
            "aid": 1234,
            "pages": [
                {"page": 1, "cid": 11, "duration": 30},
                {"page": 2, "cid": 22, "duration": 70},
            ],
            "pubdate": 1700000000,
        },
    }
    return response


def test_bilibili_downloader_e2e_uses_playurl_and_range_without_subprocess(tmp_path):
    content = b"e2e-audio-bytes"
    audio_url = "https://upos-sz-mirrorcos.bilivideo.com/e2e.m4s?sign=ok"
    playurl_data = _dash_payload(_track(30216, 64000, audio_url))
    config = {"tikhub": {"api_key": "test_key"}}
    with patch(
        "video_transcript_api.downloaders.base.load_config", return_value=config
    ):
        downloader = BilibiliDownloader()
    downloader.config = config

    class _TempManager:
        def create_temp_file(self, suffix=""):
            return str(tmp_path / f"e2e{suffix}")

        def untrack_file(self, path):
            return None

    downloader.temp_manager = _TempManager()
    downloader._validate_media_file = lambda _: True

    def request_get(url, **kwargs):
        if "x/web-interface/view" in url:
            return _official_view_response()
        if url == PLAYURL_URL:
            return _playurl_ok(playurl_data)
        raise AssertionError(f"unexpected outbound url: {url}")

    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        side_effect=request_get,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[content]),
    ) as managed, patch(
        "video_transcript_api.downloaders.bilibili.probe_audio_duration",
        return_value=70.0,
    ) as probe:
        info = downloader.get_download_info(URL)

    probe.assert_called_once()
    assert Path(probe.call_args.args[0]).parent == tmp_path
    assert info.downloaded is True
    assert info.file_ext == "m4a"
    assert info.local_file == str(tmp_path / "e2e.m4a")
    assert Path(info.local_file).read_bytes() == content
    assert managed.call_count == 1
    assert managed.call_args.kwargs["headers"]["Referer"] == (
        f"https://www.bilibili.com/video/{BV_ID}"
    )
    assert downloader.download_file(info.local_file, info.filename) == info.local_file
    source = inspect.getsource(bilibili_module)
    assert "subprocess" not in source
    assert "BBDown" not in source


def test_bbdown_binary_and_docker_stage_are_removed():
    repo_root = Path(__file__).resolve().parents[2]
    assert not (repo_root / "BBDown" / "BBDown").exists()
    dockerfile = (repo_root / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "BBDOWN_FROM" not in dockerfile
    assert "COPY --from=bbdown" not in dockerfile


# ---------------------------------------------------------------------------
# durl segmentation, preview rejection and shared deadline hardening
# ---------------------------------------------------------------------------

S1_MAIN = "https://upos.example/seg1.m4s?sig=one"
S1_BACKUP = "https://backup.example/seg1.m4s?sig=oneb"
S2_MAIN = "https://upos.example/seg2.m4s?sig=two"
S2_BACKUP = "https://backup.example/seg2.m4s?sig=twob"


def _durl_payload(*segments):
    return {
        "durl": [
            {"url": main, "backup_url": list(backups)} for main, *backups in segments
        ]
    }


def _by_url(content_by_url, failures=()):
    def managed(method, url, **kwargs):
        if url in failures:
            return _cdn_response(failures[url])
        return _cdn_response(200, chunks=[content_by_url[url]])

    return managed


def _leftovers(tmp_path):
    return sorted(p.name for p in tmp_path.glob(".bilibili-*"))


def test_two_segment_durl_downloads_in_order_and_merges_to_audio(tmp_path):
    segment_bytes = _real_audio("-c:a", "aac")
    payload = _durl_payload((S1_MAIN, S1_BACKUP), (S2_MAIN, S2_BACKUP))
    content_by_url = {S1_MAIN: segment_bytes, S2_MAIN: segment_bytes}

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url(content_by_url),
    ) as managed:
        written = download_audio(
            **_download_kwargs(
                tmp_path, expected_duration_sec=4, validate_candidate=probe_audio_duration
            )
        )

    dest = tmp_path / "audio.m4a"
    assert written == 2 * len(segment_bytes)
    assert [entry.args[1] for entry in managed.call_args_list] == [S1_MAIN, S2_MAIN]
    actual = probe_audio_duration(str(dest))
    assert actual is not None and 3.5 <= actual <= 4.5
    assert _leftovers(tmp_path) == []


def test_mid_segment_main_failure_switches_to_that_segments_backup(tmp_path):
    segment_bytes = _real_audio("-c:a", "aac")
    payload = _durl_payload((S1_MAIN, S1_BACKUP), (S2_MAIN, S2_BACKUP))
    content_by_url = {S1_MAIN: segment_bytes, S2_BACKUP: segment_bytes}

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url(content_by_url, {S2_MAIN: 403}),
    ) as managed, _captured_warnings() as lines:
        download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=4, validate_candidate=probe_audio_duration)
        )

    assert [entry.args[1] for entry in managed.call_args_list] == [S1_MAIN, S2_MAIN, S2_BACKUP]
    assert (tmp_path / "audio.m4a").exists()
    assert any("stage=durl_segment segment=2" in line for line in lines)
    assert _leftovers(tmp_path) == []


def test_any_segment_failing_publishes_nothing_and_cleans_all_segments(tmp_path):
    segment_bytes = _real_audio("-c:a", "aac")
    payload = _durl_payload((S1_MAIN, S1_BACKUP), (S2_MAIN, S2_BACKUP))
    content_by_url = {S1_MAIN: segment_bytes, S1_BACKUP: segment_bytes}
    failures = {S2_MAIN: 403, S2_BACKUP: 567}

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url(content_by_url, failures),
    ) as managed, _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="durl_segment_failed:2"):
            download_audio(**_download_kwargs(tmp_path, validate_candidate=probe_audio_duration))

    # All candidates failed with auth statuses: playurl is refetched once and
    # the whole track retried before giving up.
    assert [entry.args[1] for entry in managed.call_args_list] == [
        S1_MAIN, S2_MAIN, S2_BACKUP, S1_MAIN, S2_MAIN, S2_BACKUP,
    ]
    assert not (tmp_path / "audio.m4a").exists()
    assert _leftovers(tmp_path) == []
    assert any("reason=durl_segment_failed:2" in line for line in lines)


def test_multi_segment_bytes_over_max_bytes_abort_immediately(tmp_path):
    payload = _durl_payload((S1_MAIN,), (S2_MAIN,), (S2_BACKUP,))
    content_by_url = {
        S1_MAIN: b"a" * 10,
        S2_MAIN: b"b" * 10,
        S2_BACKUP: b"c" * 10,
    }

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url(content_by_url),
    ) as managed:
        with pytest.raises(DownloadSizeLimitExceeded):
            download_audio(**_download_kwargs(tmp_path, max_bytes=15))

    assert [entry.args[1] for entry in managed.call_args_list] == [S1_MAIN, S2_MAIN]
    assert not (tmp_path / "audio.m4a").exists()
    assert _leftovers(tmp_path) == []


def test_fetch_playurl_rejects_preview_only_response():
    preview_data = {
        "is_preview": 1,
        "dash": {"audio": []},
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok(preview_data),
    ), _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="preview_only"):
            fetch_playurl(BV_ID, 1234, 22, buvid3="anon-buvid3", budget=_budget())

    logs = "".join(lines)
    assert "bilibili-playurl-failed" in logs
    assert "stage=playurl" in logs
    assert "reason=preview_only" in logs


def test_download_audio_rejects_preview_stream_without_downloading(tmp_path):
    preview_data = {
        "is_preview": 1,
        "dash": {
            "audio": [
                _track(30216, 64000, "https://official.example/preview.m4s")
            ]
        },
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok(preview_data),
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request"
    ) as managed, _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="preview_only"):
            download_audio(**_download_kwargs(tmp_path))

    managed.assert_not_called()
    assert any("reason=preview_only" in line for line in lines)
    assert not (tmp_path / "audio.m4a").exists()


def test_expected_duration_mismatch_rejects_preview_only(tmp_path):
    payload = {
        **_dash_payload(
            _track(30216, 64000, "https://official.example/a.m4s")
        ),
        "timelength": 360000,
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request"
    ) as managed, _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="preview_only"):
            download_audio(
                **_download_kwargs(tmp_path, expected_duration_sec=1800)
            )

    managed.assert_not_called()
    logs = "".join(lines)
    assert "bilibili-playurl-failed" in logs
    assert "reason=preview_only" in logs
    assert not (tmp_path / "audio.m4a").exists()


def test_expected_duration_within_tolerance_downloads_normally(tmp_path):
    content = b"complete-audio-bytes"
    payload = {
        **_dash_payload(
            _track(30216, 64000, "https://official.example/a.m4s")
        ),
        "timelength": 1839488,
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[content]),
    ):
        written = download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=1840)
        )

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content


def test_download_audio_passes_shared_budget_to_fetch_playurl(tmp_path):
    budget = DownloadBudget(seconds=60)
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value={"dash": {"audio": []}},
    ) as fetch:
        with pytest.raises(BilibiliPlayurlError):
            download_audio(**_download_kwargs(tmp_path, budget=budget))

    assert fetch.call_args.kwargs["budget"] is budget
    assert "timeout" not in fetch.call_args.kwargs


def test_playurl_request_stops_when_key_fetch_exhausts_shared_budget():
    clock = [1000.0]
    budget_holder = {}

    def fake_fetch_keys(*args, **kwargs):
        # The nav request consumed the whole deadline.
        clock[0] = 1010.0
        return _API_KEYS

    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        budget = DownloadBudget(seconds=5)
        budget_holder["budget"] = budget
        with patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
            side_effect=fake_fetch_keys,
        ) as keys, patch(
            "video_transcript_api.downloaders.bilibili_playurl.requests.get"
        ) as get:
            with pytest.raises(DownloadDeadlineExceeded):
                fetch_playurl(BV_ID, 1234, 22, buvid3="anon", budget=budget)

    keys.assert_called_once()
    assert keys.call_args.kwargs["budget"] is budget_holder["budget"]
    get.assert_not_called()


def test_playurl_timeout_after_budget_expiry_raises_deadline(tmp_path):
    clock = [1000.0]

    def fake_fetch(*args, **kwargs):
        clock[0] = 1010.0
        raise requests.exceptions.ReadTimeout("timeout")

    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        budget = DownloadBudget(seconds=5)
        with patch(
            "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
            side_effect=fake_fetch,
        ):
            with pytest.raises(DownloadDeadlineExceeded):
                download_audio(**_download_kwargs(tmp_path, budget=budget))


class _SlowDripResponse:
    """Chunks keep arriving, each one on time, but the body outlives the budget."""

    def __init__(self, clock, payload_chunks):
        self._clock = clock
        self._payload_chunks = payload_chunks
        self.status_code = 200
        self.headers = {}
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        for chunk in self._payload_chunks:
            self._clock[0] += 2.0
            yield chunk

    def close(self):
        self.closed = True


def _run_with_clock(clock, fn):
    with patch(
        "video_transcript_api.utils.outbound_request_policy.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        return fn()


def test_slow_drip_nav_body_exhausts_budget_before_playurl_request(monkeypatch):
    reset_wbi_key_cache()
    clock = [1000.0]
    slow_nav = _SlowDripResponse(clock, [b"{"] * 20)
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=slow_nav,
    ) as get:
        with pytest.raises(DownloadDeadlineExceeded):
            _run_with_clock(
                clock,
                lambda: fetch_playurl(
                    BV_ID, 1234, 22, buvid3="anon", budget=DownloadBudget(seconds=5)
                ),
            )
    reset_wbi_key_cache()

    assert get.call_count == 1
    assert get.call_args.args[0] == NAV_URL
    assert slow_nav.closed is True


def test_slow_drip_playurl_body_exhausts_budget_before_any_cdn_request(tmp_path):
    reset_wbi_key_cache()
    clock = [1000.0]
    slow_playurl = _SlowDripResponse(clock, [b"{"] * 20)

    def request_get(url, **kwargs):
        return _nav_response() if url == NAV_URL else slow_playurl

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        side_effect=request_get,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request"
    ) as managed:
        with pytest.raises(DownloadDeadlineExceeded):
            _run_with_clock(
                clock,
                lambda: download_audio(
                    **_download_kwargs(tmp_path, budget=DownloadBudget(seconds=5))
                ),
            )
    reset_wbi_key_cache()

    assert get.call_count == 2
    assert managed.assert_not_called() is None
    assert slow_playurl.closed is True
    assert not (tmp_path / "audio.m4a").exists()


def test_oversized_api_body_is_capped():
    reset_wbi_key_cache()
    response = _api_response({"code": 0})
    response.iter_content.return_value = iter([b"x" * (1024 * 1024)] * 3)
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=response,
    ):
        with pytest.raises(DownloadSizeLimitExceeded):
            fetch_playurl(BV_ID, 1234, 22, buvid3="anon", budget=_budget())
    reset_wbi_key_cache()
    assert response.close.called


def test_single_segment_durl_is_extracted_to_pure_audio(tmp_path):
    segment_bytes = _real_audio("-c:a", "aac", "-c:v", "libx264", "-pix_fmt", "yuv420p")
    payload = _durl_payload(
        ("https://cdn.example/audio.mp4?sig=one", "https://backup.example/a.mp4?sig=two")
    )

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[segment_bytes]),
    ) as managed:
        download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=2, validate_candidate=probe_audio_duration)
        )

    dest = tmp_path / "audio.m4a"
    assert managed.call_args.args[1] == "https://cdn.example/audio.mp4?sig=one"
    actual = probe_audio_duration(str(dest))
    assert actual is not None and 1.5 <= actual <= 2.5
    assert _leftovers(tmp_path) == []


# ---------------------------------------------------------------------------
# Candidate validation before publish and strict duration matching
# ---------------------------------------------------------------------------

def test_probe_audio_duration_real_files(tmp_path):
    audio_only = tmp_path / "a.m4s"
    audio_only.write_bytes(_real_audio("-c:a", "aac", "-movflags", "frag_keyframe+empty_moov"))
    garbage = tmp_path / "g.m4a"
    garbage.write_bytes(b"not-a-media-file")

    assert 1.5 <= probe_audio_duration(str(audio_only)) <= 2.5
    assert probe_audio_duration(str(garbage)) is None
    assert probe_audio_duration(str(tmp_path / "missing.m4a")) is None


def test_first_candidate_invalid_media_switches_to_next_and_is_cleaned_up(tmp_path):
    """Complete bytes but not real media -> next candidate is published."""
    good = "https://official.example/a.m4s?sign=ok"
    bad = "https://backup.example/a.m4s?sign=bad"
    real_bytes = _real_audio("-c:a", "aac", "-movflags", "frag_keyframe+empty_moov")
    payload = _dash_payload(_track(30216, 64000, bad, good))

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url({bad: b"complete-but-broken", good: real_bytes}),
    ) as managed, _captured_warnings() as lines:
        download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=2, validate_candidate=probe_audio_duration)
        )

    assert [entry.args[1] for entry in managed.call_args_list] == [bad, good]
    assert (tmp_path / "audio.m4a").read_bytes() == real_bytes
    assert any("reason=invalid_media" in line for line in lines)
    assert _leftovers(tmp_path) == []


def test_candidate_shorter_than_baseline_is_deleted_and_next_candidate_used(tmp_path):
    first = "https://official.example/first.m4s"
    second = "https://official.example/second.m4s"
    payload = _dash_payload(_track(30216, 64000, first, second))
    probed_paths = []
    durations = iter([10.0, 69.5])

    def validate(path):
        probed_paths.append(Path(path))
        return next(durations)

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url({first: b"preview-audio", second: b"complete-audio"}),
    ), _captured_warnings() as lines:
        download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=70, validate_candidate=validate)
        )

    assert len(probed_paths) == 2
    assert not probed_paths[0].exists()
    assert (tmp_path / "audio.m4a").read_bytes() == b"complete-audio"
    assert any("reason=duration_mismatch" in line for line in lines)
    assert _leftovers(tmp_path) == []


def test_candidate_with_unknown_duration_fails_closed(tmp_path):
    first = "https://official.example/first.m4s"
    second = "https://official.example/second.m4s"
    third = "https://official.example/third.m4s"
    payload = _dash_payload(_track(30216, 64000, first, second, third))
    outcomes = iter([None, float("nan"), 69.5])

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        side_effect=_by_url({first: b"one", second: b"two", third: b"three"}),
    ) as managed, _captured_warnings() as lines:
        download_audio(
            **_download_kwargs(tmp_path, expected_duration_sec=70, validate_candidate=lambda _: next(outcomes))
        )

    assert managed.call_count == 3
    logs = "".join(lines)
    assert logs.count("reason=invalid_media") == 1
    assert logs.count("reason=duration_mismatch") == 1
    assert (tmp_path / "audio.m4a").read_bytes() == b"three"
    assert _leftovers(tmp_path) == []


def test_timelength_is_the_baseline_when_metadata_duration_is_missing(tmp_path):
    url = "https://official.example/a.m4s"
    payload = {**_dash_payload(_track(30216, 64000, url)), "timelength": 70000}

    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[b"too-short"]),
    ), _captured_warnings() as lines:
        with pytest.raises(BilibiliPlayurlError, match="duration_mismatch"):
            download_audio(
                **_download_kwargs(tmp_path, expected_duration_sec=None, validate_candidate=lambda _: 10.0)
            )

    assert any("reason=duration_mismatch" in line for line in lines)
    assert not (tmp_path / "audio.m4a").exists()


@pytest.mark.parametrize(
    ("baseline", "actual", "rejected"),
    [
        (30, 29.0, False),
        (30, 27.9, True),
        (30, 10.0, True),
        (100, 98.0, False),
        (100, 97.9, True),
        (1840, 1839.488, False),
        (1840, 1564.0, True),
        (14, 1.2, True),
        (100, None, True),
        (100, 0, True),
        (100, -3.0, True),
        (100, float("nan"), True),
        (100, float("inf"), True),
        (None, 1.0, False),
        (0, 1.0, False),
        (-5, 1.0, False),
        (float("inf"), 1.0, False),
    ],
)
def test_duration_mismatch_is_strict_for_short_medium_and_long_videos(
    baseline, actual, rejected
):
    assert is_duration_mismatch(actual, baseline) is rejected


def _downloader_with_probed_duration(tmp_path, probed_duration, untracked):
    config = {"tikhub": {"api_key": "test_key"}}
    with patch(
        "video_transcript_api.downloaders.base.load_config", return_value=config
    ):
        downloader = BilibiliDownloader()
    downloader.config = config

    class _TempManager:
        def create_temp_file(self, suffix=""):
            return str(tmp_path / f"e2e{suffix}")

        def untrack_file(self, path):
            untracked.append(path)
            return None

    downloader.temp_manager = _TempManager()
    downloader._validate_media_file = lambda _: True
    return downloader


@pytest.mark.parametrize(
    ("probed_duration", "rejected"),
    [(10.0, True), (68.5, False), (None, True), (1564.0 / 1840 * 70, True)],
    ids=["short_rejected", "within_tolerance", "unknown_rejected", "preview_rejected"],
)
def test_downloader_publishes_only_candidates_with_full_duration(
    tmp_path, probed_duration, rejected
):
    """Page 2 lasts 70s in official metadata; short or unknown audio is dropped."""
    content = b"probed-audio-bytes"
    audio_url = "https://upos-sz-mirrorcos.bilivideo.com/e2e.m4s?sign=ok"
    playurl_data = _dash_payload(_track(30216, 64000, audio_url))
    untracked = []
    downloader = _downloader_with_probed_duration(tmp_path, probed_duration, untracked)

    def request_get(url, **kwargs):
        if "x/web-interface/view" in url:
            return _official_view_response()
        if url == PLAYURL_URL:
            return _playurl_ok(playurl_data)
        raise AssertionError(f"unexpected outbound url: {url}")

    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        side_effect=request_get,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[content]),
    ), patch(
        "video_transcript_api.downloaders.bilibili.probe_audio_duration",
        return_value=probed_duration,
    ) as probe, _captured_warnings() as lines:
        if rejected:
            with pytest.raises(BilibiliPlayurlError, match="bilibili-playurl-failed"):
                downloader.get_download_info(URL)
        else:
            info = downloader.get_download_info(URL)
            assert Path(info.local_file).read_bytes() == content

    local_file = tmp_path / "e2e.m4a"
    assert probe.call_count == 1
    # Probed on the unpublished sibling temp file, not on the final path.
    assert Path(probe.call_args.args[0]).parent == tmp_path
    assert local_file.exists() is not rejected
    assert downloader.last_media_duration is None
    assert _leftovers(tmp_path) == []
    if rejected:
        assert untracked == []
        assert any("bilibili-playurl-failed" in line for line in lines)
