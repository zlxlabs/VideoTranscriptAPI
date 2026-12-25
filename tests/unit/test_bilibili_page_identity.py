"""Regression tests for Bilibili page-aware video identities.

The requested page must select that page's ``cid`` for the WBI playurl call
under the page-aware identity, and a page the official metadata cannot resolve
must fail loudly as a playurl error instead of silently falling back to P1 or
the retired TikHub path.
"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.bilibili_playurl import BilibiliPlayurlError


BV_ID = "BV1AoEg6SEW4"
CANONICAL_URL = f"https://www.bilibili.com/video/{BV_ID}"
P1_URL = f"{CANONICAL_URL}?p=1"
P2_URL = f"{CANONICAL_URL}?p=2"

_MISSING = object()

BBDOWN_SECTIONS = {
    "section_missing": _MISSING,
    "legacy_executable_keys": {
        "executable": "BBDown/BBDown.exe",
        "executable_linux": "BBDown/BBDown",
        "executable_mac": "BBDown/BBDown_Mac",
        "audio_only": True,
        "timeout": 300,
    },
    "legacy_switch_true": {"use_bbdown": True},
}

METADATA = {
    "aid": 1234,
    "title": "Page-aware title",
    "author": "Page-aware author",
    "description": "desc",
    "duration": 150,
    "pages": [
        {"page": 1, "cid": 111, "duration": 30},
        {"page": 2, "cid": 222, "duration": 120},
    ],
}


class _TempManager:
    """Keeps each final target under tmp_path without pre-creating bytes."""

    def __init__(self, root):
        self.root = Path(root)
        self.final_files = 0

    def create_temp_file(self, suffix=""):
        self.final_files += 1
        return self.root / f"final_{self.final_files}{suffix}"

    def untrack_file(self, path):
        return None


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
    downloader._fetch_bilibili_official_metadata = Mock(return_value=dict(METADATA))
    return downloader


def _forbid_tikhub(downloader):
    tikhub = Mock(side_effect=AssertionError("TikHub must not be called for Bilibili"))
    downloader.make_api_request = tikhub
    return tikhub


def _playurl_data():
    return {
        "timelength": 120000,
        "dash": {
            "audio": [
                {
                    "id": 30216,
                    "bandwidth": 64000,
                    "codecs": "mp4a.40.2",
                    "baseUrl": "https://upos.example/audio.m4a",
                }
            ]
        },
    }


def _fake_download(recorder):
    def download_audio(plan, **kwargs):
        recorder.append(kwargs)
        Path(kwargs["target_path"]).write_bytes(b"media")

    return download_audio


def test_same_downloader_passes_each_requested_page_cid_to_playurl(tmp_path):
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)
    playurl_calls = []
    download_calls = []

    def fetch_playurl(**kwargs):
        playurl_calls.append(kwargs)
        return _playurl_data()

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl",
        side_effect=fetch_playurl,
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_fake_download(download_calls),
    ):
        first_page = downloader.get_video_info(P1_URL)
        second_page = downloader.get_video_info(P2_URL)
        replay = downloader.get_video_info(P2_URL)

    assert [call["cid"] for call in playurl_calls] == [111, 222]
    assert all(call["bvid"] == BV_ID for call in playurl_calls)
    assert len(download_calls) == 2
    assert first_page["video_id"] == BV_ID
    assert second_page["video_id"] == f"{BV_ID}_p2"
    assert replay is second_page
    assert "cid" not in first_page
    assert "cid" not in second_page
    for page in (first_page, second_page):
        assert page["downloaded"] is True
        assert page["video_title"] == "Page-aware title"
        assert page["author"] == "Page-aware author"
        assert Path(page["local_file"]).read_bytes() == b"media"
    tikhub.assert_not_called()


@pytest.mark.parametrize(
    "bbdown", BBDOWN_SECTIONS.values(), ids=BBDOWN_SECTIONS.keys()
)
def test_new_downloader_uses_requested_page_with_legacy_config_and_rejects_b23(
    tmp_path, bbdown
):
    downloader = _make_downloader(tmp_path, bbdown)
    tikhub = _forbid_tikhub(downloader)
    playurl_calls = []
    download_calls = []

    def fetch_playurl(**kwargs):
        playurl_calls.append(kwargs)
        return _playurl_data()

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl",
        side_effect=fetch_playurl,
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_fake_download(download_calls),
    ):
        result = downloader.get_video_info(P2_URL)
        with pytest.raises(ValueError, match="Bilibili"):
            downloader.get_video_info("https://b23.tv/short")

    assert result["video_id"] == f"{BV_ID}_p2"
    assert [call["cid"] for call in playurl_calls] == [222]
    assert len(download_calls) == 1
    tikhub.assert_not_called()


def test_out_of_range_page_fails_as_playurl_error_without_page_fallback(tmp_path):
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)
    playurl = Mock(side_effect=AssertionError("playurl must not run without a page cid"))

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl", playurl
    ), pytest.raises(BilibiliPlayurlError, match="stage=metadata reason=page_missing"):
        downloader.get_video_info(f"{CANONICAL_URL}?p=3")

    playurl.assert_not_called()
    downloader._fetch_bilibili_official_metadata.assert_called_once_with(BV_ID)
    tikhub.assert_not_called()


def test_download_info_reports_page_aware_identity_and_m4a_extension(tmp_path):
    downloader = _make_downloader(tmp_path)
    _forbid_tikhub(downloader)
    download_calls = []

    with patch(
        "video_transcript_api.downloaders.bilibili.fetch_playurl",
        return_value=_playurl_data(),
    ), patch(
        "video_transcript_api.downloaders.bilibili.download_audio",
        side_effect=_fake_download(download_calls),
    ):
        info = downloader.get_download_info(P2_URL)

    assert downloader.extract_video_id(P1_URL) == BV_ID
    assert downloader.extract_video_id(P2_URL) == f"{BV_ID}_p2"
    assert info.downloaded is True
    assert info.file_ext == "m4a"
    assert info.download_url is None
    assert info.filename == Path(info.local_file).name
    assert Path(info.local_file).read_bytes() == b"media"
