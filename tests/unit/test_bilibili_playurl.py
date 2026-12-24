"""Pure-Python Bilibili WBI playurl selection and bounded Range download tests.

No test performs real network I/O or spawns external binaries. Console output
is ASCII-only English.
"""

import inspect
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
    is_shorter_than_expected,
    ordered_candidate_urls,
    select_audio_tracks,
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
    response.json.return_value = payload
    return response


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
        data = fetch_playurl(BV_ID, 1234, 22, sessdata=None, buvid3="anon-buvid3")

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


def test_playurl_request_sends_sessdata_only_when_configured():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({}),
    ) as get:
        fetch_playurl(BV_ID, 1234, 22, sessdata="session-value", buvid3="anon")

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
            fetch_playurl(BV_ID, 1234, 22, buvid3="anon")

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
            "urls": [
                "https://cdn.example/audio.m4a?sig=one",
                "https://backup.example/audio.m4a?sig=two",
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
    ) as managed:
        info = downloader.get_download_info(URL)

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

def test_multi_segment_durl_fails_loudly_and_logs_token():
    data = {
        "durl": [
            {"url": "https://cdn.example/part1.m4a?sig=one"},
            {"url": "https://cdn.example/part2.m4a?sig=two"},
        ]
    }
    with _captured_warnings() as lines:
        with pytest.raises(
            BilibiliPlayurlError, match="multi_segment_durl_unsupported"
        ):
            select_audio_tracks(data)

    logs = "".join(lines)
    assert "bilibili-playurl-failed" in logs
    assert "stage=track_selection" in logs
    assert "reason=multi_segment_durl_unsupported" in logs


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
            fetch_playurl(BV_ID, 1234, 22, buvid3="anon-buvid3")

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


def test_fetch_playurl_with_budget_redraws_timeout_before_each_request():
    class _FakeBudget:
        def __init__(self):
            self.calls = 0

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

    assert keys.call_args.kwargs["timeout"] == (1.0, 1.0)
    assert get.call_args.kwargs["timeout"] == (2.0, 2.0)
    assert budget.calls == 2


def test_fetch_playurl_without_budget_uses_plain_timeout():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ) as keys, patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({"dash": {"audio": []}}),
    ) as get:
        fetch_playurl(BV_ID, 1234, 22, buvid3="anon", timeout=(1.5, 2.5))

    assert keys.call_args.kwargs["timeout"] == (1.5, 2.5)
    assert get.call_args.kwargs["timeout"] == (1.5, 2.5)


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
    assert keys.call_args.kwargs["timeout"] == (5.0, 5.0)
    get.assert_not_called()


def test_fetch_playurl_propagates_shared_timeout_to_keys_and_request():
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_wbi_keys",
        return_value=_API_KEYS,
    ) as keys, patch(
        "video_transcript_api.downloaders.bilibili_playurl.requests.get",
        return_value=_playurl_ok({"dash": {"audio": []}}),
    ) as get:
        fetch_playurl(BV_ID, 1234, 22, buvid3="anon", timeout=(1.5, 2.5))

    assert keys.call_args.kwargs["timeout"] == (1.5, 2.5)
    assert get.call_args.kwargs["timeout"] == (1.5, 2.5)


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


def test_short_video_preview_stream_rejected_by_declared_timelength(tmp_path):
    payload = {
        **_dash_payload(_track(30216, 64000, "https://official.example/a.m4s")),
        "timelength": 10000,
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request"
    ) as managed:
        with pytest.raises(BilibiliPlayurlError, match="preview_only"):
            download_audio(**_download_kwargs(tmp_path, expected_duration_sec=30))

    managed.assert_not_called()


@pytest.mark.parametrize(
    ("expected", "actual", "rejected"),
    [
        (30, 25.0, False),
        (30, 24.9, True),
        (100, 86.0, False),
        (100, 84.9, True),
        (1840, 1839.488, False),
        (14, 1.0, False),
        (None, 1.0, False),
        (100, None, False),
        (100, 0, False),
    ],
)
def test_shortfall_threshold_covers_short_medium_long_videos(
    expected, actual, rejected
):
    assert is_shorter_than_expected(actual, expected) is rejected


def _downloader_with_probed_duration(tmp_path, probed_duration, download_calls):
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
            download_calls.append(("untrack", path))
            return None

    downloader.temp_manager = _TempManager()

    def validate(path):
        downloader.last_media_duration = probed_duration
        return True

    downloader._validate_media_file = validate
    return downloader


@pytest.mark.parametrize(
    ("probed_duration", "rejected"),
    [(10.0, True), (65.5, False), (None, False)],
    ids=["preview_rejected", "within_tolerance", "duration_unknown"],
)
def test_downloaded_audio_far_shorter_than_expected_is_deleted(
    tmp_path, probed_duration, rejected
):
    """Page 2 lasts 70s in official metadata; a 10s file must not survive."""
    content = b"probed-audio-bytes"
    audio_url = "https://upos-sz-mirrorcos.bilivideo.com/e2e.m4s?sign=ok"
    playurl_data = _dash_payload(_track(30216, 64000, audio_url))
    download_calls = []
    downloader = _downloader_with_probed_duration(
        tmp_path, probed_duration, download_calls
    )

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
    ) as managed, _captured_warnings() as lines:
        if rejected:
            with pytest.raises(BilibiliPlayurlError, match="preview_only"):
                downloader.get_download_info(URL)
        else:
            info = downloader.get_download_info(URL)
            assert Path(info.local_file).read_bytes() == content

    assert managed.call_count == 1
    local_file = tmp_path / "e2e.m4a"
    assert local_file.exists() is not rejected
    if rejected:
        assert any(
            "stage=media_duration" in line and "reason=preview_only" in line
            for line in lines
        )
        assert download_calls == [("untrack", local_file)]
    else:
        assert not any("reason=preview_only" in line for line in lines)
        assert download_calls == []


def test_single_segment_durl_fallback_downloads_normally(tmp_path):
    content = b"durl-audio-bytes"
    payload = {
        "durl": [
            {
                "url": "https://cdn.example/audio.m4a?sig=one",
                "backup_url": ["https://backup.example/audio.m4a?sig=two"],
            }
        ]
    }
    with patch(
        "video_transcript_api.downloaders.bilibili_playurl.fetch_playurl",
        return_value=payload,
    ), patch(
        "video_transcript_api.downloaders.bilibili_playurl.managed_request",
        return_value=_cdn_response(200, chunks=[content]),
    ) as managed:
        written = download_audio(**_download_kwargs(tmp_path))

    assert written == len(content)
    assert (tmp_path / "audio.m4a").read_bytes() == content
    assert managed.call_args.args[1] == "https://cdn.example/audio.m4a?sig=one"
