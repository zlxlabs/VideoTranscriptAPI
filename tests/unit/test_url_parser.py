"""
Unit tests for URLParser module

Test coverage:
- URL parsing for all platforms (YouTube, Bilibili, Douyin, Xiaohongshu, Xiaoyuzhou)
- Short URL resolution (single boundary, hop-by-hop, SSRF pre-check)
- Generic URL handling
- Error handling
"""

import ipaddress
import ssl
from contextlib import contextmanager
from urllib.parse import urlparse

import pytest
from unittest.mock import Mock, patch

import urllib3

from video_transcript_api.utils.url_parser import (
    MAX_SHORT_URL_HOPS,
    URLParser,
    ParsedURL,
    ShortURLResolveError,
    parse_url,
    extract_platform,
)


def _redirect(location=None, status_code=302):
    """Minimal stand-in for a requests response carrying only headers/status."""
    response = Mock()
    response.headers = {"Location": location} if location else {}
    response.status_code = status_code
    return response


class _FakeSession:
    """Short-link Session double: records every request, never touches network."""

    def __init__(self, head_responses=(), get_responses=()):
        self.head = Mock(side_effect=list(head_responses))
        self.get = Mock(side_effect=list(get_responses))
        self.closed = False

    def close(self):
        self.closed = True

    def requested_urls(self):
        return [
            call.args[0]
            for call in list(self.head.call_args_list) + list(self.get.call_args_list)
        ]


def _offline_validate(url):
    """Delegate literal-IP hosts to the real SSRF validator (zero DNS lookups).

    Short-link hosts are not resolved here: these tests cover the expansion
    boundary, not the validator's DNS logic (see test_url_validator).
    """
    from video_transcript_api.utils.url_validator import validate_url_safe

    host = (urlparse(url).hostname or "").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return url
    return validate_url_safe(url)


@contextmanager
def _expansion(head_responses=(), get_responses=(), validate=None):
    """Patch the dedicated Session and the pre-request SSRF check."""
    session = _FakeSession(head_responses, get_responses)
    validator = Mock(side_effect=validate or _offline_validate)
    with patch(
        "video_transcript_api.utils.url_parser._build_short_url_session",
        return_value=session,
    ), patch(
        "video_transcript_api.utils.url_parser.validate_url_safe", validator
    ):
        yield session, validator


class TestURLParserBasic:
    """Test basic URL parsing functionality"""

    def test_youtube_standard_url(self):
        """Test standard YouTube URL parsing"""
        parser = URLParser()
        result = parser.parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"
        assert not result.is_short_url
        assert result.original_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    def test_youtube_short_url(self):
        """youtu.be ids are parsed from the URL string; no HTTP request is made."""
        parser = URLParser()
        with patch(
            "video_transcript_api.utils.url_parser._build_short_url_session",
            side_effect=AssertionError("youtu.be must not trigger any HTTP request"),
        ):
            result = parser.parse("https://youtu.be/dQw4w9WgXcQ")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"
        assert result.is_short_url
        assert result.normalized_url == "https://youtu.be/dQw4w9WgXcQ"

    def test_youtube_shorts_url(self):
        """Test YouTube Shorts URL"""
        parser = URLParser()
        result = parser.parse("https://www.youtube.com/shorts/dQw4w9WgXcQ")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_youtube_live_url(self):
        """Test YouTube Live URL"""
        parser = URLParser()
        result = parser.parse("https://www.youtube.com/live/dQw4w9WgXcQ")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_bilibili_bv_url(self):
        """Test Bilibili BV URL"""
        parser = URLParser()
        result = parser.parse("https://www.bilibili.com/video/BV1xx411c7mD")

        assert result.platform == "bilibili"
        assert result.video_id == "BV1xx411c7mD"
        assert not result.is_short_url

    def test_bilibili_av_url(self):
        """Test Bilibili AV URL"""
        parser = URLParser()
        result = parser.parse("https://www.bilibili.com/video/av12345678")

        assert result.platform == "bilibili"
        assert result.video_id == "av12345678"

    def test_bilibili_page_number_is_part_of_video_identity(self):
        """P1 keeps the BV identity while later pages get distinct identities."""
        parser = URLParser()
        first_page = parser.parse("https://www.bilibili.com/video/BV1AoEg6SEW4?p=1")
        second_page = parser.parse("https://www.bilibili.com/video/BV1AoEg6SEW4?p=2")
        leading_zero_page = parser.parse(
            "https://www.bilibili.com/video/BV1AoEg6SEW4?p=02"
        )

        assert first_page.video_id == "BV1AoEg6SEW4"
        assert second_page.video_id == "BV1AoEg6SEW4_p2"
        assert leading_zero_page.video_id == "BV1AoEg6SEW4_p2"
        assert first_page.video_id != second_page.video_id

    def test_bilibili_short_url(self):
        """b23.tv stops at the first hop that yields a canonical BV id."""
        parser = URLParser()
        with _expansion(
            head_responses=[
                _redirect("https://www.bilibili.com/video/BV1yJCjz2EKY?p=1")
            ]
        ) as (session, _validator):
            result = parser.parse("https://b23.tv/MyUUpKI")

        assert result.platform == "bilibili"
        assert result.video_id == "BV1yJCjz2EKY"
        assert result.is_short_url
        assert session.head.call_count == 1
        assert session.get.call_count == 0
        assert session.head.call_args.args[0] == "https://b23.tv/MyUUpKI"
        assert session.head.call_args.kwargs["allow_redirects"] is False
        # The landing page is never contacted: canonical id came from Location.
        assert all("bilibili.com" not in url for url in session.requested_urls())

    def test_douyin_url(self):
        """Test Douyin URL"""
        parser = URLParser()
        result = parser.parse("https://www.douyin.com/video/7123456789012345678")

        assert result.platform == "douyin"
        assert result.video_id == "7123456789012345678"

        note = parser.parse("https://www.douyin.com/note/7123456789012345678")
        assert note.platform == "douyin"
        assert note.video_id == "7123456789012345678"

    def test_xiaohongshu_url(self):
        """Test Xiaohongshu URL"""
        parser = URLParser()
        result = parser.parse("https://www.xiaohongshu.com/explore/64abc123def456gh7890ijkl")

        assert result.platform == "xiaohongshu"
        assert result.video_id == "64abc123def456gh7890ijkl"

    def test_xiaoyuzhou_url(self):
        """Test Xiaoyuzhou URL"""
        parser = URLParser()
        result = parser.parse("https://www.xiaoyuzhoufm.com/episode/687893e0a12f9ff06a98a597")

        assert result.platform == "xiaoyuzhou"
        assert result.video_id == "687893e0a12f9ff06a98a597"

        with_query = parser.parse(
            "https://www.xiaoyuzhoufm.com/episode/687893e0a12f9ff06a98a597?utm_source=copy"
        )
        assert with_query.platform == "xiaoyuzhou"
        assert with_query.video_id == "687893e0a12f9ff06a98a597"

    def test_apple_podcast_episode_url(self):
        """Test Apple Podcast episode URL (video_id is the episode id)"""
        parser = URLParser()
        result = parser.parse(
            "https://podcasts.apple.com/us/podcast/lex-fridman-podcast/id1434243584?i=1000774912806"
        )

        assert result.platform == "apple_podcast"
        assert result.video_id == "1000774912806"

    def test_apple_podcast_show_url(self):
        """Test Apple Podcast show URL (falls back to show id)"""
        parser = URLParser()
        result = parser.parse(
            "https://podcasts.apple.com/us/podcast/lex-fridman-podcast/id1434243584"
        )

        assert result.platform == "apple_podcast"
        assert result.video_id == "1434243584"

    def test_wechat_channels_url(self):
        """Test WeChat Channels URL"""
        parser = URLParser()
        result = parser.parse("https://weixin.qq.com/sph/AOzokRxWHz")

        assert result.platform == "wechat_channels"
        assert result.video_id == "AOzokRxWHz"
        assert not result.is_short_url
        assert result.original_url == "https://weixin.qq.com/sph/AOzokRxWHz"

    @pytest.mark.parametrize("url,expected_id", [
        ("https://x.com/someuser/status/1234567890", "1234567890"),
        ("https://twitter.com/someuser/status/1234567890", "1234567890"),
        ("https://mobile.twitter.com/someuser/status/1234567890", "1234567890"),
        ("https://www.x.com/someuser/status/1234567890", "1234567890"),
        ("https://x.com/someuser/status/1234567890?s=20&t=abcdef", "1234567890"),
        ("https://twitter.com/someuser/status/1234567890?s=20", "1234567890"),
        ("https://x.com/someuser/status/1234567890/video/1", "1234567890"),
        ("https://twitter.com/someuser/statuses/1234567890", "1234567890"),
    ])
    def test_twitter_url_parsing(self, url, expected_id):
        """Test X(Twitter) URL parsing for various domain/subdomain/path formats"""
        parser = URLParser()
        result = parser.parse(url)

        assert result.platform == "twitter"
        assert result.video_id == expected_id
        assert not result.is_short_url
        assert result.original_url == url

    @pytest.mark.parametrize("url", [
        "https://x.com/someuser/status/1234567890",
        "https://twitter.com/someuser/status/1234567890",
        "https://mobile.twitter.com/someuser/status/1234567890",
        "https://x.com/someuser",
        "https://twitter.com/someuser",
    ])
    def test_twitter_extract_platform(self, url):
        """Test extract_platform identifies X(Twitter) correctly"""
        assert extract_platform(url) == "twitter"

    @pytest.mark.parametrize("url", [
        "https://notx.com/u/status/1234567890",
        "https://x.com.evil.com/u/status/1234567890",
        "https://example.com/?q=x.com",
        "https://example.com/notx.com/status/123",
        "https://example.com/x.com/status/123",
    ])
    def test_twitter_false_positives(self, url):
        """Test host-boundary matching prevents false positives for x.com"""
        parser = URLParser()
        result = parser.parse(url)
        assert result.platform != "twitter"
        assert extract_platform(url) != "twitter"

    @pytest.mark.parametrize("url,expected_id", [
        ("https://x.com/i/spaces/1AKEmvYqbrOKL", "1AKEmvYqbrOKL"),
        ("https://twitter.com/i/spaces/1AKEmvYqbrOKL", "1AKEmvYqbrOKL"),
        ("https://mobile.twitter.com/i/spaces/1AKEmvYqbrOKL", "1AKEmvYqbrOKL"),
        ("https://www.x.com/i/spaces/1AKEmvYqbrOKL", "1AKEmvYqbrOKL"),
        ("https://x.com/i/spaces/1AKEmvYqbrOKL/peek", "1AKEmvYqbrOKL"),
        ("https://x.com/i/spaces/1AKEmvYqbrOKL/peek?s=20", "1AKEmvYqbrOKL"),
        ("https://x.com/i/spaces/1AKEmvYqbrOKL/", "1AKEmvYqbrOKL"),
        ("https://x.com/i/spaces/1AKEmvYqbrOKL?s=20", "1AKEmvYqbrOKL"),
    ])
    def test_twitter_space_url_parsing(self, url, expected_id):
        """X Space replay links parse as twitter_space, never as twitter/generic."""
        parser = URLParser()
        result = parser.parse(url)

        assert result.platform == "twitter_space"
        assert result.video_id == expected_id
        assert not result.is_short_url
        assert result.original_url == url
        assert extract_platform(url) == "twitter_space"

    def test_twitter_space_id_length_enforced(self):
        """Resolver only accepts 13-char Space ids, so the parser must not
        hand a wrong-length id downstream as if it were a valid Space."""
        parser = URLParser()
        result = parser.parse("https://x.com/i/spaces/short")
        assert result.platform != "twitter_space"

    @pytest.mark.parametrize("url,expected_id", [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?list=PLtest&v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ])
    def test_youtube_legal_forms(self, url, expected_id):
        """YouTube legal forms must stay youtube (issue #75)."""
        # Non-short URLs never touch the network: parse without any mock.
        parser = URLParser()
        result = parser.parse(url)
        assert result.platform == "youtube"
        assert result.video_id == expected_id

    def test_youtube_short_link_form(self):
        """youtu.be short link resolves without real network (issue #75)."""
        parser = URLParser()
        with patch('requests.head') as mock_head:
            mock_response = Mock()
            mock_response.url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            mock_head.return_value = mock_response
            result = parser.parse("https://youtu.be/dQw4w9WgXcQ")
        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    @pytest.mark.parametrize("url", [
        "https://example.com/watch?v=d84",
        "https://video.twimg.com/amplify_video/2098781203050405894/pl/U6mq-9ejWo_YqRl5.m3u8?tag=29&v=d84&variant_version=1",
    ])
    def test_non_youtube_v_param_not_youtube(self, url):
        """Non-YouTube URLs with v= must not parse as youtube (issue #75)."""
        parser = URLParser()
        result = parser.parse(url)
        assert result.platform != "youtube"
        assert result.video_id != "d84"

    @pytest.mark.parametrize("url", [
        "https://example.com/watch?v=d84",
        "https://video.twimg.com/amplify_video/2098781203050405894/pl/U6mq-9ejWo_YqRl5.m3u8?tag=29&v=d84&variant_version=1",
    ])
    def test_non_youtube_v_param_extract_platform(self, url):
        """extract_platform must agree: no youtube for v= on other hosts."""
        assert extract_platform(url) != "youtube"

    def test_generic_url(self):
        """Test generic URL (no platform matched)"""
        parser = URLParser()
        result = parser.parse("https://example.com/video/123")

        assert result.platform == "generic"
        assert len(result.video_id) == 16  # MD5 hash (16 chars)
        assert not result.is_short_url


class TestURLParserShortURL:
    """Known short domains are expanded hop by hop inside URLParser only."""

    def test_hop_stops_as_soon_as_canonical_id_is_visible(self):
        """First Location already carries BV id: no second hop, no landing page hit."""
        parser = URLParser()
        watch_url = "https://www.bilibili.com/video/BV1yJCjz2EKY?p=1"
        with _expansion(head_responses=[_redirect(watch_url)]) as (session, _v):
            result = parser.parse("https://b23.tv/MyUUpKI")

        assert (result.platform, result.video_id) == ("bilibili", "BV1yJCjz2EKY")
        assert result.normalized_url == watch_url
        assert session.requested_urls() == ["https://b23.tv/MyUUpKI"]
        assert session.closed is True

    def test_two_hops_with_intermediate_short_link(self):
        """An intermediate hop without a canonical id is followed once more."""
        parser = URLParser()
        with _expansion(
            head_responses=[
                _redirect("https://b23.tv/second-hop"),
                _redirect("https://www.bilibili.com/video/BV1AoEg6SEW4?p=2"),
            ]
        ) as (session, _validator):
            result = parser.parse("https://b23.tv/first-hop")

        assert (result.platform, result.video_id) == ("bilibili", "BV1AoEg6SEW4_p2")
        assert session.requested_urls() == [
            "https://b23.tv/first-hop",
            "https://b23.tv/second-hop",
        ]

    def test_relative_location_is_joined_against_current_hop(self):
        """A protocol-relative Location is urljoin'ed against the producing hop."""
        parser = URLParser()
        with _expansion(
            head_responses=[_redirect("//www.bilibili.com/video/BV1xx411c7mD")]
        ) as (session, _validator):
            result = parser.parse("https://b23.tv/abc123")

        assert result.video_id == "BV1xx411c7mD"
        assert result.normalized_url == "https://www.bilibili.com/video/BV1xx411c7mD"
        assert session.head.call_count == 1

    def test_private_ip_location_is_rejected_before_any_request(self):
        """SSRF pre-check runs before the request for the hop target is sent."""
        parser = URLParser()
        with _expansion(
            head_responses=[_redirect("http://127.0.0.1/x")]
        ) as (session, validator):
            with pytest.raises(ShortURLResolveError, match="出站请求策略"):
                parser.parse("https://b23.tv/MyUUpKI")

        # Only the original short link was contacted; 127.0.0.1 never was.
        assert session.requested_urls() == ["https://b23.tv/MyUUpKI"]
        checked = [call.args[0] for call in validator.call_args_list]
        assert "http://127.0.0.1/x" in checked

    def test_hop_limit_stops_expansion(self):
        """A redirect loop longer than the hop budget fails instead of spinning."""
        parser = URLParser()
        loop = [_redirect("https://b23.tv/loop")] * (MAX_SHORT_URL_HOPS + 1)
        with _expansion(head_responses=loop) as (session, _validator):
            with pytest.raises(ShortURLResolveError, match="跳"):
                parser.parse("https://b23.tv/MyUUpKI")

        assert session.head.call_count == MAX_SHORT_URL_HOPS

    def test_non_http_location_is_rejected(self):
        """A Location pointing outside http/https never reaches a request."""
        parser = URLParser()
        with _expansion(head_responses=[_redirect("file:///etc/passwd")]) as (
            session,
            _validator,
        ):
            with pytest.raises(ShortURLResolveError, match="协议"):
                parser.parse("https://b23.tv/MyUUpKI")

        assert session.head.call_count == 1

    def test_hop_without_location_raises(self):
        """A hop that answers without Location cannot be expanded."""
        parser = URLParser()
        with _expansion(head_responses=[_redirect(None, status_code=200)]):
            with pytest.raises(ShortURLResolveError, match="跳转地址"):
                parser.parse("https://b23.tv/MyUUpKI")

    def test_head_unsupported_falls_back_to_get_within_same_hop(self):
        """404 on HEAD without Location retries the same hop once with GET."""
        parser = URLParser()
        with _expansion(
            head_responses=[_redirect(None, status_code=404)],
            get_responses=[_redirect("https://www.bilibili.com/video/BV1xx411c7mD")],
        ) as (session, _validator):
            result = parser.parse("https://b23.tv/abc123")

        assert result.video_id == "BV1xx411c7mD"
        assert session.head.call_count == 1
        assert session.get.call_count == 1
        assert session.get.call_args.kwargs["stream"] is True
        assert session.get.call_args.kwargs["allow_redirects"] is False

    def test_transport_failure_after_retries_raises(self):
        """Retry budget already lives on the Session; exhaustion is a hard error."""
        import requests

        parser = URLParser()
        with _expansion(
            head_responses=[requests.exceptions.ConnectionError("SSL EOF")]
        ):
            with pytest.raises(ShortURLResolveError, match="重试已耗尽"):
                parser.parse("https://b23.tv/MyUUpKI")

    def test_dedicated_session_retries_ssl_eof_within_budget(self):
        """The dedicated Session retries SSLEOFError twice and not POST."""
        import requests
        from video_transcript_api.utils.url_parser import _build_short_url_session

        session = _build_short_url_session()
        observed = []

        def capture_adapter(adapter, request, **kwargs):
            observed.append(adapter.max_retries)
            response = _redirect("https://example.com")
            response.cookies = requests.cookies.RequestsCookieJar()
            response.raw = None
            return response

        with patch("video_transcript_api.utils.outbound_request_policy._verified_ips", return_value=["1.2.3.4"]), patch(
            "video_transcript_api.utils.outbound_request_policy.PinnedIPHTTPAdapter.send", capture_adapter
        ):
            session.head("https://b23.tv/x")
        retry = observed[0]

        assert (retry.total, retry.connect, retry.read) == (2, 2, 1)
        assert retry.backoff_factor == 0.3
        assert retry.redirect == 0
        assert retry.allowed_methods == frozenset({"HEAD", "GET"})

        error = ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
        first = retry.increment(method="HEAD", url="/x", error=error)
        second = first.increment(method="HEAD", url="/x", error=error)
        with pytest.raises(urllib3.exceptions.MaxRetryError):
            second.increment(method="HEAD", url="/x", error=error)

    def test_untrusted_host_with_platform_path_is_not_accepted(self):
        """A platform-looking path on a foreign host is not a canonical identity.

        Gate finding correctness.short_redirect_untrusted_host: matching the
        platform regex against the whole URL text lets any host smuggle
        `/video/BV...` in its path or query and be mistaken for the real video.
        """
        parser = URLParser()
        spoof = (
            "https://evil.example/watch/video/BV1xx411c7mD"
            "?next=https://www.bilibili.com/video/BV1xx411c7mD"
        )
        with _expansion(
            head_responses=[_redirect(spoof), _redirect(None, status_code=200)]
        ) as (session, _validator):
            with pytest.raises(ShortURLResolveError):
                parser.parse("https://b23.tv/MyUUpKI")

        # The spoof host was followed (SSRF-checked), but never trusted as identity.
        assert session.requested_urls() == ["https://b23.tv/MyUUpKI", spoof]

    def test_platform_owned_host_still_accepted(self):
        """Legitimate platform subdomains keep resolving (suffix match, not equality)."""
        parser = URLParser()
        with _expansion(
            head_responses=[
                _redirect("https://m.bilibili.com/video/BV1xx411c7mD?p=3")
            ]
        ):
            result = parser.parse("https://b23.tv/MyUUpKI")

        assert (result.platform, result.video_id) == ("bilibili", "BV1xx411c7mD_p3")

    def test_unknown_platform_landing_page_raises(self):
        """A known short link that lands on an unrecognisable page fails loudly."""
        parser = URLParser()
        with _expansion(
            head_responses=[
                _redirect("https://example.com/no-video-id"),
                _redirect(None, status_code=200),
            ]
        ) as (session, _validator):
            with pytest.raises(ShortURLResolveError):
                parser.parse("https://b23.tv/MyUUpKI")

        assert session.requested_urls() == [
            "https://b23.tv/MyUUpKI",
            "https://example.com/no-video-id",
        ]


class TestURLParserErrorHandling:
    """Test error handling"""

    def test_empty_url(self):
        """Test empty URL raises ValueError"""
        parser = URLParser()
        with pytest.raises(ValueError, match="URL must be a non-empty string"):
            parser.parse("")

    def test_none_url(self):
        """Test None URL raises ValueError"""
        parser = URLParser()
        with pytest.raises(ValueError, match="URL must be a non-empty string"):
            parser.parse(None)

    def test_invalid_url_returns_generic(self):
        """Test invalid URL returns generic platform"""
        parser = URLParser()
        result = parser.parse("not-a-valid-url")

        assert result.platform == "generic"
        assert len(result.video_id) == 16


class TestURLParserConvenienceFunctions:
    """Test convenience functions"""

    def test_parse_url_function(self):
        """Test parse_url convenience function"""
        result = parse_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        assert isinstance(result, ParsedURL)
        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_extract_platform_function(self):
        """Test extract_platform convenience function"""
        platform = extract_platform("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert platform == "youtube"

        platform = extract_platform("https://www.bilibili.com/video/BV1test")
        assert platform == "bilibili"

        platform = extract_platform("https://weixin.qq.com/sph/AOzokRxWHz")
        assert platform == "wechat_channels"

        platform = extract_platform("https://example.com/video/123")
        assert platform == "generic"


class TestURLParserEdgeCases:
    """Test edge cases and special scenarios"""

    def test_url_with_query_parameters(self):
        """Test URL with multiple query parameters"""
        parser = URLParser()
        result = parser.parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30s&list=PLtest")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_url_with_fragment(self):
        """Test URL with fragment"""
        parser = URLParser()
        result = parser.parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ#comment")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_url_case_sensitivity(self):
        """Test URL parsing is case-insensitive for domains"""
        parser = URLParser()
        result = parser.parse("https://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ")

        assert result.platform == "youtube"
        assert result.video_id == "dQw4w9WgXcQ"

    def test_duplicate_parsing(self):
        """Test parsing the same URL twice returns consistent results"""
        parser = URLParser()
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        result1 = parser.parse(url)
        result2 = parser.parse(url)

        assert result1.platform == result2.platform
        assert result1.video_id == result2.video_id

    def test_hash_id_consistency(self):
        """Test generic URL hash ID is consistent"""
        parser = URLParser()
        url = "https://example.com/video/123"

        result1 = parser.parse(url)
        result2 = parser.parse(url)

        assert result1.video_id == result2.video_id
        assert len(result1.video_id) == 16


# Production fixture: real 302 Location for https://xhslink.cn/o/2SDXgXldd0a
# (2026-09-21, GET with mobile UA). Producer contract — do not simplify.
XHSLINK_CN_SHORT = "https://xhslink.cn/o/2SDXgXldd0a"
XHSLINK_CN_LONG = (
    "https://www.xiaohongshu.com/discovery/item/6aafeb9a000000002b0275ff"
    "?app_platform=android&ignoreEngage=true&app_version=9.46.1"
    "&share_from_user_hidden=true&xsec_source=app_share&type=video"
    "&xsec_token=CB24bGFHn-ES913xIejqR5V6aQGE_jGKZXujm3veWoz8c%3D"
    "&author_share=1&xhsshare=CopyLink&shareRedId=NztDNjg2PU48PkdFPz0zRzozQEk1NzpB"
    "&apptime=1789951860&share_id=2006952a55e441e5a7cbf6d20be50cc7"
    "&share_channel=copy_link&track_code=2SDXgXldd0a"
)


class TestXhslinkCn:
    """xhslink.cn / xhslink.com use GET + mobile UA directly (one hop)."""

    def test_is_short_url(self):
        assert URLParser()._is_short_url(XHSLINK_CN_SHORT) is True

    def test_parse_production_fixture(self):
        parser = URLParser()
        with _expansion(get_responses=[_redirect(XHSLINK_CN_LONG)]) as (session, _v):
            result = parser.parse(XHSLINK_CN_SHORT)

        assert result.platform == "xiaohongshu"
        assert result.video_id == "6aafeb9a000000002b0275ff"
        assert result.is_short_url is True
        # xhslink never sends HEAD: Xiaohongshu answers HEAD with a login wall.
        assert session.head.call_count == 0
        assert session.get.call_count == 1
        assert session.get.call_args.args[0] == XHSLINK_CN_SHORT
        assert session.get.call_args.kwargs["stream"] is True
        assert session.get.call_args.kwargs["allow_redirects"] is False

    def test_expansion_sends_user_agent(self):
        from video_transcript_api.utils.url_parser import SHORT_URL_USER_AGENT

        parser = URLParser()
        with _expansion(get_responses=[_redirect(XHSLINK_CN_LONG)]) as (session, _v):
            parser.parse(XHSLINK_CN_SHORT)

        headers = session.get.call_args.kwargs.get("headers") or {}
        assert headers.get("User-Agent") == SHORT_URL_USER_AGENT

    def test_xhslink_com_expansion_sends_user_agent(self):
        from video_transcript_api.utils.url_parser import SHORT_URL_USER_AGENT

        parser = URLParser()
        short = "https://xhslink.com/o/2SDXgXldd0a"
        with _expansion(get_responses=[_redirect(XHSLINK_CN_LONG)]) as (session, _v):
            result = parser.parse(short)

        headers = session.get.call_args.kwargs.get("headers") or {}
        assert headers.get("User-Agent") == SHORT_URL_USER_AGENT
        assert result.platform == "xiaohongshu"

    def test_extract_platform(self):
        assert extract_platform(XHSLINK_CN_SHORT) == "xiaohongshu"


class TestDouyinShortUrl:
    """v.douyin.com expands without UA and lands on iesdouyin share pages."""

    SHORT = "https://v.douyin.com/iRNBho6u/"
    # Production shape: mobile share landing page under iesdouyin.com.
    LANDING = (
        "https://www.iesdouyin.com/share/video/7298145681699622182/"
        "?region=CN&mid=7298145736566127401"
    )

    def test_expansion_sends_no_user_agent(self):
        """v.douyin.com must expand without UA (mobile UA splits traffic)."""
        parser = URLParser()
        with _expansion(head_responses=[_redirect(self.LANDING)]) as (session, _v):
            result = parser.parse(self.SHORT)

        assert session.head.call_args.kwargs.get("headers") is None
        assert session.get.call_count == 0
        assert result.platform == "douyin"
        assert result.video_id == "7298145681699622182"

    def test_iesdouyin_share_page_is_recognised(self):
        parser = URLParser()
        result = parser.parse(self.LANDING)

        assert result.platform == "douyin"
        assert result.video_id == "7298145681699622182"
        assert result.is_short_url is False


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])


@pytest.mark.parametrize("video_id", ["short", "dQw4w9WgXcQextra", "dQw4w9WgXc!"])
def test_youtube_requires_exact_eleven_character_id(video_id):
    with pytest.raises(ValueError):
        URLParser().parse(f"https://www.youtube.com/watch?v={video_id}")


def test_youtube_watch_pattern_accepts_following_query_parameters():
    import re
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30s&list=PLtest"
    assert re.search(URLParser.PATTERNS["youtube"][0], url).group(1) == "dQw4w9WgXcQ"
    assert URLParser().parse(url).video_id == "dQw4w9WgXcQ"
    with pytest.raises(ValueError):
        URLParser().parse("https://youtu.be/dQw4w9WgXcQextra?si=private")
