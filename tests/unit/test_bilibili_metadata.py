"""Unit tests for BilibiliDownloader metadata resilience.

Background (the bug this guards against)
----------------------------------------
``_fetch_metadata`` used to call ``get_video_info`` after fetching the
official Bilibili ``x/web-interface/view`` metadata. That call triggers a
full audio download, so a download timeout propagated and discarded the
title/author already fetched from the official API, leaving the task with a
garbage title (the short-link code) and ``author="Unknown"``.

The fix (L1 + L2):
- L1: the metadata phase relies only on the official API. It never starts a
  download and never sends a TikHub request: Bilibili has a single download
  path, so the retired ``bbdown.use_bbdown`` switch selects nothing,
  whatever value a legacy config still carries.
- L2: the official API is hardened with a buvid3 cookie + retry/backoff so
  risk-control responses (code -412 / -799 / -509) and transient timeouts
  self-heal instead of falling straight back to the video id.

All network calls are mocked. No emoji / Chinese in console output per repo rule.
"""

from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
import requests

from video_transcript_api.downloaders.bilibili import BilibiliDownloader


BV_ID = "BV1AoEg6SEW4"
URL = f"https://www.bilibili.com/video/{BV_ID}"
OFFICIAL_VIEW_URL = f"https://api.bilibili.com/x/web-interface/view?bvid={BV_ID}"

_MISSING = object()

# Every ``bbdown`` section whose download behaviour the retired switch used
# to change. All three must behave identically now that it is gone; the
# legacy ``true`` value is covered by its own test below.
BBDOWN_SECTIONS = {
    "section_missing": _MISSING,
    "switch_omitted": {"audio_only": True},
    "legacy_switch_false": {"use_bbdown": False},
}
BBDOWN_CASES = pytest.mark.parametrize(
    "bbdown", BBDOWN_SECTIONS.values(), ids=BBDOWN_SECTIONS.keys()
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _make_downloader(bbdown=_MISSING) -> BilibiliDownloader:
    """Build a downloader whose ``bbdown`` section is ``bbdown`` (absent by
    default), with the instance config forced to the same value."""
    cfg = {"tikhub": {"api_key": "test_key"}}
    if bbdown is not _MISSING:
        cfg["bbdown"] = bbdown
    with patch(
        "video_transcript_api.downloaders.base.load_config",
        return_value=cfg,
    ):
        dl = BilibiliDownloader()
    # Ensure instance config matches even if load_config patch missed
    dl.config = cfg
    return dl


def _official_response(code: int = 0, title: str = "Real Title",
                       author: str = "Real Author") -> Mock:
    """Build a fake requests.Response for the official view API."""
    resp = Mock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "code": code,
        "message": "0" if code == 0 else "err",
        "data": {
            "title": title,
            "desc": "a description",
            "owner": {"name": author, "mid": 123},
            "duration": 100,
            "pages": [{"page": 2, "cid": 22, "duration": 100}],
            "pubdate": 1700000000,
        } if code == 0 else None,
    }
    return resp


def test_official_metadata_preserves_pages_and_selects_page_duration():
    downloader = _make_downloader()
    response = _official_response()
    pages = [
        {"page": 1, "cid": 11, "duration": 30},
        {"page": 2, "cid": 22, "duration": 70},
    ]
    response.json.return_value["data"].update(aid=1234, pages=pages)
    with patch("video_transcript_api.downloaders.bilibili.requests.get", return_value=response):
        official = downloader._fetch_bilibili_official_metadata(BV_ID)
        metadata = downloader.get_metadata(URL + "?p=2")
    assert official["aid"] == 1234
    assert official["pages"] == pages
    assert metadata.duration == 70


@pytest.mark.parametrize("value", [None, 0, -1, "70", True, float("nan"), float("inf")])
def test_page_duration_invalid_never_uses_total(value):
    downloader = _make_downloader()
    response = _official_response()
    response.json.return_value["data"]["pages"] = [None, {}, {"page": 2, "duration": value}]
    with patch("video_transcript_api.downloaders.bilibili.requests.get", return_value=response):
        assert downloader.get_metadata(URL + "?p=2").duration is None


def test_missing_page_never_uses_total():
    downloader = _make_downloader()
    response = _official_response()
    response.json.return_value["data"]["pages"] = [None, {}, {"page": 1, "duration": 10}]
    with patch("video_transcript_api.downloaders.bilibili.requests.get", return_value=response):
        assert downloader.get_metadata(URL + "?p=2").duration is None


def _tikhub_stub() -> Mock:
    """A working TikHub client for the retired Bilibili path.

    It answers both endpoints successfully, so if the code under test still
    takes that path the test fails on the outbound call itself (or on the
    TikHub title/cid leaking into the result), never on an incidental stub
    error being swallowed.
    """
    video = {
        "title": "TikHub title",
        "owner": {"name": "TikHub owner"},
        "cid": 101,
        "pages": [{"page": 1, "cid": 101}, {"page": 2, "cid": 202}],
    }

    def make_api_request(endpoint, params):
        if endpoint.endswith("fetch_one_video"):
            return {"code": 200, "data": {"data": video}}
        return {
            "code": 200,
            "data": {
                "data": {
                    "dash": {"audio": [{"baseUrl": "https://audio.invalid/101"}]}
                }
            },
        }

    return Mock(side_effect=make_api_request)


@contextmanager
def _metadata_phase(dl):
    """Observe both download paths while a metadata fetch runs.

    ``make_api_request`` is the TikHub client and ``_get_video_info_playurl``
    the audio download. Yields ``(tikhub, audio_download)`` so each test can
    assert that the metadata phase used neither.
    """
    dl.make_api_request = _tikhub_stub()
    bbdown_download = Mock(
        side_effect=AssertionError(
            "the metadata phase must not start an audio download"
        )
    )
    with patch.object(dl, "_get_video_info_playurl", bbdown_download):
        yield dl.make_api_request, bbdown_download


# ---------------------------------------------------------------------------
# L1: the metadata phase uses no download path
# ---------------------------------------------------------------------------

@BBDOWN_CASES
def test_official_ok_metadata_uses_no_download_path(bbdown):
    """Official API success -> full metadata (and no cid) with neither the
    BBDown download nor the TikHub client invoked during the metadata phase,
    whether ``bbdown`` is absent, carries no switch or a legacy ``false``."""
    dl = _make_downloader(bbdown)
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ) as mock_get, _metadata_phase(dl) as (tikhub, bbdown_download):
        meta = dl.get_metadata(f"{URL}?p=2")

    assert meta.title == "Real Title"
    assert meta.author == "Real Author"
    assert meta.description == "a description"
    assert meta.duration == 100
    assert meta.extra == {"author_id": 123, "pubdate": 1700000000}
    assert meta.video_id == f"{BV_ID}_p2"
    assert meta.platform == "bilibili"
    # The official lookup strips the page suffix: one request per video.
    assert mock_get.call_args.args[0] == OFFICIAL_VIEW_URL
    tikhub.assert_not_called()
    bbdown_download.assert_not_called()


def test_legacy_switch_true_behaves_like_a_config_without_the_switch():
    """Production still carries ``use_bbdown: true``. Its metadata must equal
    what a config without the switch produces - same fields, no cid - and the
    switch-less side must not reach for TikHub to get there."""
    legacy = _make_downloader({"use_bbdown": True})
    switchless = _make_downloader()
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ), _metadata_phase(legacy) as (legacy_tikhub, legacy_download), _metadata_phase(
        switchless
    ) as (switchless_tikhub, switchless_download):
        legacy_meta = legacy.get_metadata(f"{URL}?p=2")
        switchless_meta = switchless.get_metadata(f"{URL}?p=2")

    assert switchless_meta == legacy_meta
    assert legacy_meta.extra == {"author_id": 123, "pubdate": 1700000000}
    for tikhub, bbdown_download in (
        (legacy_tikhub, legacy_download),
        (switchless_tikhub, switchless_download),
    ):
        tikhub.assert_not_called()
        bbdown_download.assert_not_called()


def test_official_ok_bbdown_would_fail_regression():
    """REGRESSION: reproduces the reported bug. Official API succeeds but the
    downloader (BBDown) would fail. Metadata must still be correct, never the
    BV id / Unknown fallback, and the failing download must never run."""
    dl = _make_downloader()
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(title="69_guide", author="white_rabbit"),
    ), _metadata_phase(dl) as (tikhub, bbdown_download):
        bbdown_download.side_effect = ValueError(
            "BBDown failed: net_http_request_timedout, 120"
        )
        meta = dl.get_metadata(URL)

    assert meta.title == "69_guide"
    assert meta.author == "white_rabbit"
    assert meta.author != "Unknown"
    tikhub.assert_not_called()
    bbdown_download.assert_not_called()


# ---------------------------------------------------------------------------
# L2: official API hardening (retry + cookie + fallback)
# ---------------------------------------------------------------------------

def test_official_412_then_ok_retries():
    """Risk-control code -412 on first call, success on retry -> correct
    metadata, and requests.get is called more than once."""
    dl = _make_downloader()
    responses = [_official_response(code=-412), _official_response(title="After Retry")]
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        side_effect=responses,
    ) as mock_get, patch(
        "video_transcript_api.downloaders.bilibili.time.sleep", return_value=None
    ), _metadata_phase(dl) as (tikhub, bbdown_download):
        meta = dl.get_metadata(URL)

    assert meta.title == "After Retry"
    assert mock_get.call_count >= 2
    tikhub.assert_not_called()
    bbdown_download.assert_not_called()


@BBDOWN_CASES
def test_official_all_fail_falls_back_to_video_id_without_tikhub(bbdown):
    """All official API attempts fail -> title is the page-aware video id
    (stable), author is empty and no cid is fabricated; neither download path
    is consulted. Never a garbage short-link code or a TikHub title."""
    dl = _make_downloader(bbdown)
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        side_effect=requests.exceptions.Timeout("timeout"),
    ), patch(
        "video_transcript_api.downloaders.bilibili.time.sleep", return_value=None
    ), _metadata_phase(dl) as (tikhub, bbdown_download):
        meta = dl.get_metadata(f"{URL}?p=2")

    assert meta.title == f"{BV_ID}_p2"
    assert meta.author == ""
    assert meta.duration is None
    assert meta.extra == {}
    tikhub.assert_not_called()
    bbdown_download.assert_not_called()


def test_buvid3_cookie_attached():
    """The official API request carries a buvid3 cookie to dodge IP-level
    risk control."""
    dl = _make_downloader()
    with patch(
        "video_transcript_api.downloaders.bilibili.requests.get",
        return_value=_official_response(),
    ) as mock_get, _metadata_phase(dl) as (tikhub, bbdown_download):
        dl.get_metadata(URL)

    _, kwargs = mock_get.call_args
    cookies = kwargs.get("cookies") or {}
    headers = kwargs.get("headers") or {}
    cookie_header = headers.get("Cookie", "")
    assert "buvid3" in cookies or "buvid3" in cookie_header
    tikhub.assert_not_called()
    bbdown_download.assert_not_called()
