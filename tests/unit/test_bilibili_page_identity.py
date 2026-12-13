"""Regression tests for Bilibili page-aware video identities.

Bilibili has a single download path (BBDown): the requested page must reach
the BBDown subprocess as ``-p <N>`` under the page-aware identity, and a page
BBDown cannot deliver must surface as the BBDown failure instead of silently
falling back to another page or to the retired TikHub path.
"""

import io
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from video_transcript_api.downloaders.bilibili import BilibiliDownloader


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


class _Clock:
    """Monotonic clock that only advances through sleep(), so nothing waits."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _TempManager:
    """Keeps every BBDown attempt directory and the final file under tmp_path."""

    def __init__(self, root):
        self.root = root
        self.attempts = 0
        self.current = None
        self.final_files = 0

    def create_temp_dir(self, prefix="tmp_"):
        self.attempts += 1
        self.current = self.root / f"attempt_{self.attempts}"
        self.current.mkdir()
        return str(self.current)

    def create_temp_file(self, suffix=""):
        self.final_files += 1
        return str(self.root / f"final_{self.final_files}{suffix}")


class _BbdownProcess:
    """One BBDown run: publishes ``media_name`` into the current attempt
    directory (when given) before its first poll, then reports ``exit_code``."""

    def __init__(self, exit_code, temp_manager, media_name=None):
        self.exit_code = exit_code
        self.temp_manager = temp_manager
        self.media_name = media_name
        self.published = False
        self.pid = 4321
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")

    def poll(self):
        if not self.published:
            self.published = True
            if self.media_name is not None:
                (self.temp_manager.current / self.media_name).write_bytes(b"media")
        return self.exit_code

    def wait(self, timeout=None):
        return self.exit_code


@contextmanager
def _bbdown_harness(processes):
    """Make ``get_video_info`` drive ``processes`` as the real BBDown runs:
    the executable check passes, time only advances through sleep(), and the
    finished process group is reported as gone. Yields the Popen mock."""
    clock = _Clock()
    with patch(
        "video_transcript_api.downloaders.bilibili.os.path.exists", return_value=True
    ), patch(
        "video_transcript_api.downloaders.bilibili.subprocess.Popen",
        side_effect=processes,
    ) as popen, patch(
        "video_transcript_api.downloaders.bilibili.time.monotonic",
        side_effect=clock.monotonic,
    ), patch(
        "video_transcript_api.downloaders.bilibili.time.sleep",
        side_effect=clock.sleep,
    ), patch(
        "video_transcript_api.downloaders.bilibili.os.killpg",
        side_effect=ProcessLookupError,
    ):
        yield popen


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


def _selected_pages(popen):
    """The ``-p`` value of every BBDown argv Popen received."""
    pages = []
    for entry in popen.call_args_list:
        args = entry.args[0]
        assert args[1] == CANONICAL_URL
        pages.append(args[args.index("-p") + 1])
    return pages


def test_same_downloader_passes_each_requested_page_to_bbdown(tmp_path):
    """One downloader asked for P1 then P2 runs BBDown once per page with that
    page in ``-p`` and keeps both results apart under the page-aware identity;
    repeating a URL is served from the page-scoped cache, not re-downloaded."""
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)
    runs = [
        _BbdownProcess(0, downloader.temp_manager, f"[{BV_ID}]title.m4a")
        for _ in range(2)
    ]

    with _bbdown_harness(runs) as popen:
        first_page = downloader.get_video_info(P1_URL)
        second_page = downloader.get_video_info(P2_URL)
        replay = downloader.get_video_info(P2_URL)

    assert _selected_pages(popen) == ["1", "2"]
    assert first_page["video_id"] == BV_ID
    assert second_page["video_id"] == f"{BV_ID}_p2"
    assert "cid" not in first_page
    assert "cid" not in second_page
    assert replay is second_page
    for page in (first_page, second_page):
        assert page["downloaded"] is True
        assert Path(page["local_file"]).read_bytes() == b"media"
    tikhub.assert_not_called()


def test_new_downloader_passes_requested_page_to_bbdown(tmp_path):
    """A fresh downloader resolves the requested page itself, and an unexpanded
    b23 input fails locally (issue #463) without starting BBDown or calling
    TikHub."""
    downloader = _make_downloader(tmp_path)
    tikhub = _forbid_tikhub(downloader)
    run = _BbdownProcess(0, downloader.temp_manager, f"[{BV_ID}]p2.m4a")

    with _bbdown_harness([run]) as popen:
        result = downloader.get_video_info(P2_URL)
        with pytest.raises(ValueError, match="Bilibili"):
            downloader.get_video_info("https://b23.tv/short")

    assert result["video_id"] == f"{BV_ID}_p2"
    assert _selected_pages(popen) == ["2"]
    tikhub.assert_not_called()


@pytest.mark.parametrize("bbdown", BBDOWN_SECTIONS.values(), ids=BBDOWN_SECTIONS.keys())
@pytest.mark.parametrize(
    ("url", "exit_code", "stage"),
    [
        (P2_URL, 1, "process_exit_1"),
        (f"{CANONICAL_URL}?p=3", 0, "media_missing"),
    ],
    ids=["later_page_exits_nonzero", "out_of_range_page_yields_no_media"],
)
def test_undeliverable_page_fails_as_bbdown_error_without_page_fallback(
    tmp_path, bbdown, url, exit_code, stage
):
    """A page BBDown cannot deliver fails loudly: every attempt asks BBDown for
    exactly that page (never page 1), the error is the BBDown supervisor
    failure carrying attempt/stage, and TikHub is never consulted."""
    downloader = _make_downloader(tmp_path, bbdown)
    tikhub = _forbid_tikhub(downloader)
    runs = [_BbdownProcess(exit_code, downloader.temp_manager) for _ in range(3)]
    expected_page = url.rsplit("?p=", 1)[1]

    with _bbdown_harness(runs) as popen, pytest.raises(
        ValueError, match=rf"BBDown下载失败: attempt=3, stage={stage}"
    ):
        downloader.get_video_info(url)

    assert _selected_pages(popen) == [expected_page] * 3
    assert not list(tmp_path.glob("attempt_*"))
    tikhub.assert_not_called()


def test_downloader_extracts_page_aware_identity(tmp_path):
    downloader = _make_downloader(tmp_path)

    assert downloader.extract_video_id(P1_URL) == BV_ID
    assert downloader.extract_video_id(P2_URL) == f"{BV_ID}_p2"
