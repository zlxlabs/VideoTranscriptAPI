"""
Downloader factory unit tests.

Covers:
- create_downloader returns correct downloader type for each platform URL
- Douyin / Xiaohongshu / WeChat Channels / X(Twitter) always route to MediaResolverDownloader
- MediaResolverDownloader is only constructed when its platform matches
- Unknown URLs fall back to GenericDownloader
- Various URL formats (with/without www, https/http, path params)

All console output must be in English only (no emoji, no Chinese).
"""

from unittest.mock import MagicMock, patch

import pytest

from video_transcript_api.downloaders.factory import create_downloader
from video_transcript_api.downloaders.youtube import YoutubeDownloader
from video_transcript_api.downloaders.bilibili import BilibiliDownloader
from video_transcript_api.downloaders.xiaoyuzhou import XiaoyuzhouDownloader
from video_transcript_api.downloaders.apple_podcast import ApplePodcastDownloader
from video_transcript_api.downloaders.generic import GenericDownloader
from video_transcript_api.downloaders.media_resolver import MediaResolverDownloader
from video_transcript_api.utils.logging import load_config


# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------

class TestYoutubeRouting:
    """Factory should return YoutubeDownloader for YouTube URLs."""

    @pytest.mark.parametrize("url", [
        "https://www.youtube.com/watch?v=abc123",
        "http://www.youtube.com/watch?v=abc123",
        "https://youtube.com/watch?v=abc123",
        "https://www.youtube.com/shorts/abc123",
        "https://youtu.be/abc123",
        "http://youtu.be/abc123",
        "https://www.youtube.com/watch?v=abc123&list=PLxyz",
        "https://youtube.com/embed/abc123",
    ])
    def test_youtube_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, YoutubeDownloader), (
            f"Expected YoutubeDownloader for {url}, got {type(downloader).__name__}"
        )


# ---------------------------------------------------------------------------
# Bilibili
# ---------------------------------------------------------------------------

class TestBilibiliRouting:
    """Factory should return BilibiliDownloader for Bilibili URLs."""

    @pytest.mark.parametrize("url", [
        "https://www.bilibili.com/video/BV1xx411c7XW",
        "http://www.bilibili.com/video/BV1xx411c7XW",
        "https://bilibili.com/video/BV1xx411c7XW",
        "https://www.bilibili.com/video/av12345",
        "https://b23.tv/abc123",
        "http://b23.tv/abc123",
    ])
    def test_bilibili_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, BilibiliDownloader), (
            f"Expected BilibiliDownloader for {url}, got {type(downloader).__name__}"
        )


# ---------------------------------------------------------------------------
# Douyin / Xiaohongshu / WeChat Channels / X(Twitter) -> MediaResolver
# ---------------------------------------------------------------------------

class TestMediaResolverPlatformRouting:
    """These platforms always route to MediaResolverDownloader (no config flag)."""

    @pytest.mark.parametrize("url", [
        # Douyin
        "https://www.douyin.com/video/1234567890",
        "http://www.douyin.com/video/1234567890",
        "https://douyin.com/video/1234567890",
        "https://v.douyin.com/abc123/",
        "http://v.douyin.com/abc123/",
        # Xiaohongshu
        "https://www.xiaohongshu.com/explore/abc123",
        "http://www.xiaohongshu.com/explore/abc123",
        "https://xiaohongshu.com/explore/abc123",
        "https://xhslink.com/abc123",
        "http://xhslink.com/abc123",
        "https://xhslink.cn/o/abc123",
        # WeChat Channels
        "https://weixin.qq.com/sph/AOzokRxWHz",
        # X (Twitter) status and Space
        "https://x.com/someuser/status/1234567890",
        "https://twitter.com/someuser/status/1234567890?s=20",
        "https://x.com/i/spaces/1AKEmvYqbrOKL",
        "https://x.com/i/spaces/1AKEmvYqbrOKL/peek?s=20",
    ])
    def test_resolver_platform_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, MediaResolverDownloader), (
            f"Expected MediaResolverDownloader for {url}, got {type(downloader).__name__}"
        )

    def test_stale_use_media_resolver_false_is_ignored(self, monkeypatch):
        """A legacy config with downloaders.use_media_resolver=false must not restore direct routing."""
        real_config = load_config()

        def _stale_config(*args, **kwargs):
            config = dict(real_config)
            downloaders_cfg = dict(config.get("downloaders", {}))
            downloaders_cfg["use_media_resolver"] = False
            config["downloaders"] = downloaders_cfg
            return config

        monkeypatch.setattr(
            "video_transcript_api.downloaders.base.load_config", _stale_config
        )

        for url in (
            "https://www.douyin.com/video/7123",
            "https://www.xiaohongshu.com/explore/abc",
            "https://weixin.qq.com/sph/AOzokRxWHz",
            "https://x.com/someuser/status/1234567890",
        ):
            downloader = create_downloader(url)
            assert isinstance(downloader, MediaResolverDownloader), (
                f"stale flag false: expected MediaResolverDownloader for {url}, "
                f"got {type(downloader).__name__}"
            )


# ---------------------------------------------------------------------------
# Missing media_resolver config section
# ---------------------------------------------------------------------------

class TestMissingMediaResolverConfig:
    """A deployment without a media_resolver config section must keep serving other platforms."""

    def test_other_platforms_survive_and_resolver_platforms_fail_fast(self):
        """MediaResolverDownloader must not be constructed for unrelated platforms.

        With no media_resolver section, Bilibili / Youtube / Xiaoyuzhou / Apple
        Podcast / Generic must still be created, while Douyin and Xiaohongshu
        URLs must fail fast at construction time.
        """
        with patch(
            "video_transcript_api.downloaders.base.load_config",
            return_value={"tikhub": {}},
        ), patch(
            "video_transcript_api.downloaders.base.get_temp_manager",
            return_value=MagicMock(),
        ):
            assert isinstance(
                create_downloader("https://www.bilibili.com/video/BV1xx411c7XW"),
                BilibiliDownloader,
            )
            assert isinstance(
                create_downloader("https://www.youtube.com/watch?v=abc123"),
                YoutubeDownloader,
            )
            assert isinstance(
                create_downloader("https://www.xiaoyuzhoufm.com/episode/abc123"),
                XiaoyuzhouDownloader,
            )
            assert isinstance(
                create_downloader(
                    "https://podcasts.apple.com/us/podcast/show/id123456?i=987654"
                ),
                ApplePodcastDownloader,
            )
            assert isinstance(
                create_downloader("https://www.example.com/video/123"),
                GenericDownloader,
            )

            with pytest.raises(ValueError, match="media_resolver.base_url"):
                create_downloader("https://www.douyin.com/video/7123")
            with pytest.raises(ValueError, match="media_resolver.base_url"):
                create_downloader("https://www.xiaohongshu.com/explore/abc")


# ---------------------------------------------------------------------------
# Xiaoyuzhou
# ---------------------------------------------------------------------------

class TestXiaoyuzhouRouting:
    """Factory should return XiaoyuzhouDownloader for Xiaoyuzhou URLs."""

    @pytest.mark.parametrize("url", [
        "https://www.xiaoyuzhoufm.com/episode/abc123",
        "http://www.xiaoyuzhoufm.com/episode/abc123",
        "https://xiaoyuzhoufm.com/episode/abc123",
        "https://www.xiaoyuzhoufm.com/podcast/abc123",
    ])
    def test_xiaoyuzhou_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, XiaoyuzhouDownloader), (
            f"Expected XiaoyuzhouDownloader for {url}, got {type(downloader).__name__}"
        )


# ---------------------------------------------------------------------------
# Apple Podcast
# ---------------------------------------------------------------------------

class TestApplePodcastRouting:
    """Factory should return ApplePodcastDownloader for Apple Podcast URLs."""

    @pytest.mark.parametrize("url", [
        "https://podcasts.apple.com/us/podcast/lex-fridman-podcast/id1434243584?i=1000774912806",
        "https://podcasts.apple.com/cn/podcast/some-show/id123456?i=987654",
        "http://podcasts.apple.com/us/podcast/some-show/id123456",
    ])
    def test_apple_podcast_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, ApplePodcastDownloader), (
            f"Expected ApplePodcastDownloader for {url}, got {type(downloader).__name__}"
        )


# ---------------------------------------------------------------------------
# Unknown / Generic fallback
# ---------------------------------------------------------------------------

class TestOtherPlatformsUnaffected:
    """MediaResolverDownloader ranking first must not steal other platforms' URLs."""

    @pytest.mark.parametrize("url,expected", [
        ("https://www.bilibili.com/video/BV1xx411c7XW", BilibiliDownloader),
        ("https://www.youtube.com/watch?v=abc123", YoutubeDownloader),
        ("https://www.xiaoyuzhoufm.com/episode/abc123", XiaoyuzhouDownloader),
        ("https://podcasts.apple.com/us/podcast/show/id123456?i=987654", ApplePodcastDownloader),
    ])
    def test_other_platforms_unaffected(self, url, expected):
        downloader = create_downloader(url)
        assert isinstance(downloader, expected), (
            f"Expected {expected.__name__} for {url}, got {type(downloader).__name__}"
        )


class TestGenericFallback:
    """Unknown URLs should fall back to GenericDownloader."""

    @pytest.mark.parametrize("url", [
        "https://www.example.com/video/123",
        "https://vimeo.com/12345",
        "https://www.dailymotion.com/video/x7zzzzz",
        "https://unknown-site.org/watch?id=999",
        "http://some-random-site.net/media/clip.mp4",
    ])
    def test_unknown_urls(self, url):
        downloader = create_downloader(url)
        assert isinstance(downloader, GenericDownloader), (
            f"Expected GenericDownloader for {url}, got {type(downloader).__name__}"
        )
