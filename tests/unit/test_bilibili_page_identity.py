"""Regression tests for Bilibili page-aware video identities.

The audio path resolves the requested page through the official metadata
``pages[].cid`` and asks WBI ``playurl`` + bounded Range download for exactly
that cid; a page the official metadata cannot resolve fails loudly instead of
falling back to another page or to the retired TikHub path.
"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.bilibili_playurl import (
    BilibiliPlayurlError,
)


BV_ID = "BV1AoEg6SEW4"
CANONICAL_URL = f"https://www.bilibili.com/video/{BV_ID}"
P1_URL = f"{CANONICAL_URL}?p=1"
P2_URL = f"{CANONICAL_URL}?p=2"

_MISSING = object()

# Every ``bbdown`` section whose download behaviour the retired switch used
# to change. All three must behave identically now that it is gone.
BBDOWN_SECTIONS = {
    "section_missing": _MISSING,
    "switch_omitted": {"audio_only": True},
    "legacy_switch_false": {"use_bbdown": False},
}

PAGES = [
    {"page": 1, "cid": 11, "duration": 30},
    {"page": 2, "cid": 22, "duration": 70},
]


class _TempManager:
    """Keeps every download destination under tmp_path."""

    def __init__(self, root):
        self.root = root
        self.final_files = 0

    def create_temp_file(self, suffix=""):
        self.final_files += 1
        return str(self.root / f"final_{self.final_files}{suffix}")

    def untrack_file(self, path):
        return None


def _official_response(pages=None):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "code": 0,
        "message": "0",
        "data": {
            "title": "Page title",
            "desc": "page description",
            "owner": {"name": "Author", "mid": 123},
            "duration": 100,
            "aid": 1234,
            "pages": PAGES if pages is None else pages,
            "pubdate": 1700000000,
        },
    }
    return response


def _make_downloader(tmp_path, bbdown=_MISSING):
    config = {"tikhub": {"api_key": "test_key"}}
    if bbdown is not _MISSING:
        config["bbdown"] = bbdown
    with patch(
        "video_transcript_api.downloaders.base.load_config", return_value=config
    ):
        downloader = BilibiliDownloader()
    downloader.config = config
    downloader.temp_manager = _TempManager(tmp_path)
    downloader._validate_media_file = lambda _: True
    return downloader


def _forbid_tikhub(downloader):
    """Fail loudly if the retired TikHub path is taken for a Bilibili URL."""
    tikhub = Mock(side_effect=AssertionError("TikHub must not be called for Bilibili"))
    downloader.make_api_request = tikhub
    return tikhub


def _write_audio(payload=b"audio"):
    def fake_download_audio(*, dest_path, **kwargs):
        Path(dest_path).write_bytes(payload)
        return len(payload)

    return fake_download_audio


def test_same_downloader_passes_each_requested_page_to_playurl(tmp_path):
    """One downloader asked for P1 then P2 resolves each page's cid once and
    keeps both results apart under the page-aware identity; repeating a URL is
    served from the page-scoped cache, not re-downloaded."""
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_write_audio(),
    ) as download:
        first_page = downloader.get_video_info(P1_URL)
        second_page = downloader.get_video_info(P2_URL)
        replay = downloader.get_video_info(P2_URL)

    assert [call.kwargs["cid"] for call in download.call_args_list] == [11, 22]
    assert [
        call.kwargs["expected_duration_sec"] for call in download.call_args_list
    ] == [30.0, 70.0]
    assert {call.kwargs["aid"] for call in download.call_args_list} == {1234}
    assert {call.kwargs["bvid"] for call in download.call_args_list} == {BV_ID}
    assert first_page["video_id"] == BV_ID
    assert second_page["video_id"] == f"{BV_ID}_p2"
    assert "cid" not in first_page
    assert "cid" not in second_page
    assert replay is second_page
    for page in (first_page, second_page):
        assert page["downloaded"] is True
        assert Path(page["local_file"]).read_bytes() == b"audio"
    tikhub.assert_not_called()


def test_new_downloader_passes_requested_page_to_playurl(tmp_path):
    """A fresh downloader resolves the requested page itself, and an unexpanded
    b23 input fails locally (issue #463) without downloading or calling TikHub."""
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)

    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_write_audio(),
    ) as download:
        result = downloader.get_video_info(P2_URL)
        with pytest.raises(ValueError, match="Bilibili"):
            downloader.get_video_info("https://b23.tv/short")

    assert result["video_id"] == f"{BV_ID}_p2"
    assert [call.kwargs["cid"] for call in download.call_args_list] == [22]
    tikhub.assert_not_called()


@pytest.mark.parametrize("bbdown", BBDOWN_SECTIONS.values(), ids=BBDOWN_SECTIONS.keys())
def test_undeliverable_page_fails_as_playurl_error_without_page_fallback(
    tmp_path, bbdown
):
    """A page the official metadata cannot resolve fails loudly for exactly
    that page (never page 1) and TikHub is never consulted."""
    downloader = _make_downloader(tmp_path, bbdown)
    tikhub = _forbid_tikhub(downloader)
    pages = [{"page": 1, "cid": 11, "duration": 30}]

    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(pages),
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_write_audio(),
    ) as download, pytest.raises(
        BilibiliPlayurlError, match="bilibili-playurl-failed"
    ):
        downloader.get_video_info(f"{CANONICAL_URL}?p=3")

    download.assert_not_called()
    tikhub.assert_not_called()


@pytest.mark.parametrize("bbdown", BBDOWN_SECTIONS.values(), ids=BBDOWN_SECTIONS.keys())
def test_download_failure_propagates_as_playurl_error(tmp_path, bbdown):
    """A failed audio download surfaces the playurl failure instead of a
    fabricated local file or a page-1 fallback."""
    downloader = _make_downloader(tmp_path, bbdown)
    tikhub = _forbid_tikhub(downloader)

    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=BilibiliPlayurlError("bilibili-playurl-failed: reason=status_403"),
    ):
        with pytest.raises(BilibiliPlayurlError, match="bilibili-playurl-failed"):
            downloader.get_video_info(P2_URL)

    tikhub.assert_not_called()


def test_downloader_extracts_page_aware_identity(tmp_path):
    downloader = _make_downloader(tmp_path)

    assert downloader.extract_video_id(P1_URL) == BV_ID
    assert downloader.extract_video_id(P2_URL) == f"{BV_ID}_p2"
