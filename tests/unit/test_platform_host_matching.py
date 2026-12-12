"""Platform identity is decided from the real hostname, not URL substrings.

A short-link or Xiaoyuzhou domain planted in the query, fragment, or userinfo
must not select that platform, and must not open a network call. Console
output is English only.
"""

import socket
from unittest.mock import patch

import pytest

from video_transcript_api.downloaders.factory import create_downloader
from video_transcript_api.downloaders.xiaoyuzhou import XiaoyuzhouDownloader
from video_transcript_api.downloaders.youtube import YoutubeDownloader
from video_transcript_api.utils.url_parser import URLParser, extract_platform


_LOOPBACK = "127.0.0.1"

_SPOOFED = [
    f"https://{_LOOPBACK}/watch?q=b23.tv",
    "https://evil.example/page?next=https://www.xiaoyuzhoufm.com/episode/abc",
    "https://evil.example/video#b23.tv",
    "https://b23.tv@evil.example/video/BV1xx411c7mD",
    "https://xiaoyuzhoufm.com.evil.example/episode/68f7975f456ffec65ede5e47",
    "https://notyoutube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be.evil.example/dQw4w9WgXcQ",
]


@pytest.mark.parametrize("url", _SPOOFED)
def test_spoofed_substring_is_not_a_platform(url):
    """Planted short-link or platform domains do not change the real host."""
    assert extract_platform(url) == "generic"
    parsed = URLParser().parse(url)
    assert parsed.platform == "generic"


@pytest.mark.parametrize("url", _SPOOFED)
def test_spoofed_substring_opens_no_socket(url, monkeypatch):
    """Acceptance of a spoofed URL performs zero network calls."""
    monkeypatch.setattr(
        socket, "socket",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("socket opened")),
    )
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dns lookup")),
    )
    with patch("requests.get", side_effect=AssertionError("requests.get called")):
        with patch("requests.head", side_effect=AssertionError("requests.head called")):
            parsed = URLParser().parse(url)
            downloader = create_downloader(url)

    assert parsed.platform == "generic"
    assert not isinstance(downloader, (XiaoyuzhouDownloader, YoutubeDownloader))


def test_real_xiaoyuzhou_host_still_selects_downloader():
    """The real Xiaoyuzhou host keeps selecting XiaoyuzhouDownloader."""
    downloader = create_downloader(
        "https://www.xiaoyuzhoufm.com/episode/68f7975f456ffec65ede5e47"
    )
    assert isinstance(downloader, XiaoyuzhouDownloader)


def test_real_youtube_hosts_still_select_downloader():
    """watch, shorts, live, and youtu.be still select YoutubeDownloader."""
    urls = [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
    ]
    for url in urls:
        assert isinstance(create_downloader(url), YoutubeDownloader)


def test_illegal_youtube_id_rejected_before_directory_or_network(tmp_path, monkeypatch):
    """An illegal video id is refused before a task dir or a network call."""
    created = []

    def boom_mkdir(*args, **kwargs):
        created.append(args)
        raise AssertionError("directory created")

    monkeypatch.setattr(
        "os.makedirs", boom_mkdir
    )
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dns lookup")),
    )
    downloader = YoutubeDownloader()
    with patch("requests.get", side_effect=AssertionError("requests.get called")):
        with pytest.raises(ValueError):
            downloader.extract_video_id(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ/../../x"
            )

    assert created == []


def test_illegal_youtube_id_never_becomes_a_filename(tmp_path):
    """Output paths built from an id stay inside the task directory."""
    downloader = YoutubeDownloader()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    with patch.object(
        downloader.temp_manager, "get_current_task_dir", return_value=task_dir
    ):
        with pytest.raises(ValueError):
            downloader.extract_video_id(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ/../../x"
            )
        legal = downloader.extract_video_id(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        )

    output = (task_dir / f"{legal}.mp3").resolve()
    assert output.parent == task_dir.resolve()
    assert legal == "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        # A single empty trailing path segment carries no identity of its own.
        ("https://youtu.be/dQw4w9WgXcQ/", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ/", "dQw4w9WgXcQ"),
    ],
)
def test_legal_youtube_ids_still_extract(url, expected):
    """Legal watch/shorts/live/youtu.be/embed ids keep extracting."""
    assert YoutubeDownloader().extract_video_id(url) == expected


@pytest.mark.parametrize("url", [
    "https://youtu.be/dQw4w9WgXcQ/extra",
    "https://youtu.be/dQw4w9WgXcQ/../../x",
    "https://youtu.be/dQw4w9WgXcQextra",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ/extra",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ/../../x",
    "https://www.youtube.com/live/dQw4w9WgXcQ/extra/",
    "https://www.youtube.com/embed/dQw4w9WgXcQ/x",
    "https://www.youtube.com/watchfoo?v=dQw4w9WgXcQ",
])
def test_youtube_path_suffix_is_rejected_not_truncated(url):
    """A path suffix after the id is refused, never laundered into a legal id."""
    downloader = YoutubeDownloader()
    with pytest.raises(ValueError):
        downloader.extract_video_id(url)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?next=https://www.bilibili.com/video/BV1xx411c7mD?v=BV1xx411c7mD",
    "https://www.youtube.com/?next=https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/#https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.bilibili.com/?next=https://www.bilibili.com/video/BV1xx411c7mD",
    "https://www.bilibili.com/other/bilibili.com/video/BV1xx411c7mD",
    "https://www.youtube.com/watch?preview=https://example.com/?v=dQw4w9WgXcQ",
])
def test_embedded_links_do_not_supply_video_identity(url):
    parsed = URLParser().parse(url)
    assert parsed.platform == "generic"
