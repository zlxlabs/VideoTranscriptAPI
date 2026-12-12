"""标题/作者写入边界归一化的单元测试（issue #484）。

Covers:
- display_width_units 的度量口径；
- normalize_media_title 的表驱动用例（多行、行尾话题/提及/URL、超长中英文、
  ZWJ emoji 不被切开、只含话题/表情、幂等）；
- 原文保底语义（空 description、已包含原文不重复、合并顺序）；
- normalize_media_author 的单行化与限宽；
- 属性断言（不含换行/控制字符、标题 <=80、作者 <=40、改动即留原文）；
- 跨边界：MRA fixture -> MediaResolverDownloader -> merge_metadata ->
  finalize_presentation_metadata。

All console output must be in English only (no emoji, no Chinese).
"""

import json
from pathlib import Path

import pytest

from video_transcript_api.api.services.transcription import (
    finalize_presentation_metadata,
    merge_metadata,
)
from video_transcript_api.downloaders.media_resolver import MediaResolverDownloader
from video_transcript_api.utils.metadata_text import (
    AUTHOR_MAX_UNITS,
    TITLE_MAX_UNITS,
    display_width_units,
    normalize_media_author,
    normalize_media_title,
)

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "media_resolver"
    / "wechat_channels_multiline_caption.json"
)

FAMILY_EMOJI = "\U0001F468\u200D\U0001F469\u200D\U0001F467\u200D\U0001F466"
PARTY_EMOJI = "\U0001F389"

WECHAT_FIRST_LINE = "\u4e0a\u96c6\uff5c\u9648\u5a67\u970fx\u5c0f\u9e7fx\u738b\u8d8a\uff1a\u4eba\u751f\u53ea\u5c5e\u4e8e\u81ea\u5df1"
WECHAT_TAGS = [
    "#\u676d\u5dde\u4e07\u8c61\u57ce",
    "#\u9999\u6e2f\u6545\u5bab\u6587\u5316\u535a\u7269\u9986",
    "#\u4e07\u8c61\u5728\u7ecf\u7eac\u4e4b\u95f4",
    "#\u4eba\u95f4\u4e07\u8c61\u4eba\u6587\u64ad\u5ba2",
    "#\u676d\u5dde\u4e07\u8c61\u57ce16\u5468\u5e74",
    "#\u9648\u5a67\u970f",
    "#\u5c0f\u9e7f",
    "#\u738b\u8d8a",
]


def _load_wechat_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class _FakeResolverClient:
    """把 fixture 的 data 段当作 /api/resolve 的成功响应交给下载器。"""

    def __init__(self, data: dict):
        self._data = data
        self.calls = []

    def resolve(self, url, translate=False, force_refresh=False):
        self.calls.append(url)
        return self._data

    def fetch_wechat_direct(self, sph_code):
        raise AssertionError("fetch_wechat_direct must not be called")


class TestDisplayWidthUnits:
    def test_empty_string_is_zero(self):
        assert display_width_units("") == 0.0

    def test_ascii_counts_half(self):
        assert display_width_units("abcde") == 2.5

    def test_cjk_counts_full(self):
        # U+4E2D / U+6587 are East_Asian_Width=W
        assert display_width_units("\u4e2d\u6587") == 2.0

    def test_combining_mark_counts_zero(self):
        # "e" + U+0301 COMBINING ACUTE ACCENT
        assert display_width_units("e\u0301") == 0.5

    def test_zwj_sequence_counts_bases_only(self):
        # four wide emoji + three zero-width joiners
        assert display_width_units(FAMILY_EMOJI) == 4.0


class TestNormalizeMediaTitleTable:
    @pytest.mark.parametrize(
        "title, description, expected",
        [
            # multi-line: first line with letters/digits wins, rest goes to description
            ("A headline\nbody line two", "", "A headline"),
            # leading blank / empty lines are skipped
            ("\n\n  \nReal Title\nmore", "", "Real Title"),
            # trailing hashtags (with and without closing '#') are peeled off
            ("Daily update #one #two #three", "", "Daily update"),
            ("Sale #deal#", "", "Sale"),
            # trailing mention
            ("Thanks for watching @someone", "", "Thanks for watching"),
            # trailing bare URL
            ("Watch this https://example.com/clip?id=1", "", "Watch this"),
            ("Watch this www.example.com/clip", "", "Watch this"),
            # in-sentence mention / hashtag is kept
            ("contact @someone via #tag now", "", "contact @someone via #tag now"),
            # control characters removed, newline family unified
            ("A\x07B", "", "AB"),
            ("A\r\nB", "", "A"),
            ("A\u2028B", "", "A"),
            # only hashtags / only emoji / only url -> empty title, fallback upstream
            ("#one #two", "", ""),
            (PARTY_EMOJI * 5, "", ""),
            ("https://example.com/only-url", "", ""),
            # blank input
            ("   \n\n", "", ""),
            # whitespace runs collapse
            ("Hello    world", "", "Hello world"),
            # already-short single-line title is untouched (idempotent)
            ("Short Title", "", "Short Title"),
        ],
    )
    def test_title(self, title, description, expected):
        normalized, _ = normalize_media_title(title, description)
        assert normalized == expected
        # idempotent: running again on the output changes nothing
        assert normalize_media_title(normalized, _) == (normalized, _)


class TestNormalizeMediaTitleTruncation:
    def test_long_cjk_truncated_with_ellipsis(self):
        title = "\u8fd9\u662f\u4e00\u4e2a\u975e\u5e38\u957f\u7684\u4e2d\u6587\u6807\u9898" * 15
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized.endswith("\u2026")

    def test_long_english_breaks_on_word_boundary(self):
        title = "This is a very long English headline about podcasting and city life " * 4
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized.endswith("\u2026")

        kept = normalized[:-1]
        assert title.startswith(kept)
        # the cut must not sit inside a word: the source has a space right after
        assert title[len(kept)] == " "
        assert not kept.endswith(" ")

    def test_sentence_end_preferred_without_ellipsis(self):
        sentence = (
            "First sentence keeps going for a while so that it alone nearly "
            "fills the whole width budget. "
        )
        title = sentence + ("tail words that keep going " * 12)
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized == sentence.strip()
        assert not normalized.endswith("\u2026")

    def test_zwj_emoji_cluster_is_not_split(self):
        title = "\u5bb6\u5ead" + FAMILY_EMOJI * 30
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized.endswith("\u2026")

        body = normalized[:-1]
        assert not body.endswith("\u200d")
        # every ZWJ sequence that survived is complete (no dangling joiner)
        assert body.count("\u200d") % 3 == 0
        assert "\u200d\U0001F389" not in body


class TestNormalizeMediaTitlePreservation:
    def test_original_written_when_description_empty(self):
        title = "Line one\nline two #tag"
        normalized, description = normalize_media_title(title, "")
        assert normalized == "Line one"
        assert description == title

    def test_original_prepended_when_description_present(self):
        title = "Line one\nline two"
        normalized, description = normalize_media_title(title, "existing body")
        assert normalized == "Line one"
        assert description == "Line one\nline two\n\nexisting body"

    def test_no_duplicate_when_description_already_contains_original(self):
        title = "Line one\nline two"
        original_description = "Line one\nline two is the full caption."
        normalized, description = normalize_media_title(title, original_description)
        assert normalized == "Line one"
        assert description == original_description
        assert description.count("Line one") == 1

    def test_no_duplicate_when_description_matches_after_whitespace_squash(self):
        title = "Line one\nline two"
        squashed_description = "Line   one line   two"
        normalized, description = normalize_media_title(title, squashed_description)
        assert normalized == "Line one"
        assert description == squashed_description

    def test_untouched_title_leaves_description_alone(self):
        normalized, description = normalize_media_title("Short Title", "keep me")
        assert normalized == "Short Title"
        assert description == "keep me"

    def test_trailing_whitespace_stripped_from_preserved_original(self):
        normalized, description = normalize_media_title("A headline\nbody\n\n", "")
        assert normalized == "A headline"
        assert description == "A headline\nbody"


class TestNormalizeMediaAuthor:
    def test_short_author_untouched(self):
        assert normalize_media_author("Some Author") == "Some Author"

    def test_multiline_author_flattened(self):
        assert normalize_media_author("line one\nline two") == "line one line two"

    def test_control_chars_removed(self):
        assert normalize_media_author("A\x07B") == "AB"

    def test_tab_becomes_single_space(self):
        assert normalize_media_author("A\tB") == "A B"

    def test_long_author_truncated(self):
        author = normalize_media_author(
            "\u4f5c\u8005" + "\u5f88\u957f\u7684\u540d\u5b57" * 20
        )
        assert display_width_units(author) <= AUTHOR_MAX_UNITS
        assert author.endswith("\u2026")

    def test_blank_author_stays_blank(self):
        assert normalize_media_author("   \n ") == ""
        assert normalize_media_author("") == ""


class TestProperties:
    @pytest.mark.parametrize(
        "title",
        [
            "plain",
            "multi\nline\ntext",
            "trailing #tag @mention https://example.com/x",
            "\u4e2d\u6587\u6807\u9898" * 40,
            "English words " * 40,
            FAMILY_EMOJI * 10 + "\u6d4b\u8bd5" + FAMILY_EMOJI * 10,
            "\x00\x01weird\x02input\x03",
            PARTY_EMOJI * 3,
            "",
        ],
    )
    def test_title_invariants(self, title):
        normalized, description = normalize_media_title(title, "")
        assert "\n" not in normalized
        assert "\r" not in normalized
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        if normalized != title:
            squashed_original = " ".join(title.split())
            squashed_description = " ".join(description.split())
            assert squashed_original in squashed_description
            assert description.count(title.strip()) <= 1
        assert normalize_media_title(normalized, description) == (normalized, description)

    @pytest.mark.parametrize(
        "author",
        ["a", "Some Author", "line1\nline2", "x" * 300, "\u4f5c\u8005" * 100, ""],
    )
    def test_author_invariants(self, author):
        normalized = normalize_media_author(author)
        assert "\n" not in normalized
        assert "\r" not in normalized
        assert display_width_units(normalized) <= AUTHOR_MAX_UNITS
        assert normalize_media_author(normalized) == normalized


class TestWechatChannelsCaption:
    def test_first_line_becomes_title_and_original_kept(self):
        data = _load_wechat_fixture()["data"]
        normalized, description = normalize_media_title(data["title"], data["description"])

        assert normalized == WECHAT_FIRST_LINE
        assert description == data["title"]
        for tag in WECHAT_TAGS:
            assert tag in description
        assert len(WECHAT_TAGS) == 8
        assert normalize_media_title(normalized, description) == (normalized, description)


class TestCrossBoundary:
    """MRA fixture -> downloader.parse -> merge_metadata -> finalize."""

    def test_resolver_caption_is_normalized_end_to_end(self):
        body = _load_wechat_fixture()
        data = body["data"]

        downloader = MediaResolverDownloader()
        downloader._resolver_netloc = "resolver.local:8000"
        downloader._resolver_api_key = "secret-key"
        downloader.client = _FakeResolverClient(data)

        url = "https://weixin.qq.com/sph/AOzokRxWHz"
        metadata = downloader.get_metadata(url)
        assert metadata.title == data["title"]  # downloader stays raw on purpose

        parsed_metadata = {
            "video_id": metadata.video_id,
            "video_title": metadata.title,
            "title": metadata.title,
            "author": metadata.author,
            "description": metadata.description,
            "platform": metadata.platform,
        }
        merged = merge_metadata(parsed_metadata, None, url)
        assert "\n" not in merged["title"]
        assert merged["title"] == WECHAT_FIRST_LINE

        title, author, description = finalize_presentation_metadata(
            downloader=None,
            url=url,
            metadata_override=None,
            title=merged["title"],
            author=merged["author"],
            description=merged["description"],
        )
        assert title == WECHAT_FIRST_LINE
        assert author == "\u4eba\u95f4\u4e07\u8c61\u64ad\u5ba2"
        assert description == data["title"]


class TestFailureVisibility:
    """The normalization markers must stay greppable in app.log (#484)."""

    def _capture(self, call):
        from loguru import logger as loguru_logger

        records = []
        sink_id = loguru_logger.add(lambda message: records.append(str(message)), level="INFO")
        try:
            call()
        finally:
            loguru_logger.remove(sink_id)
        return records

    def test_title_marker_emitted_when_changed(self):
        records = self._capture(lambda: normalize_media_title("A headline\nbody", ""))
        assert any("METADATA-TITLE-NORMALIZED" in record for record in records)

    def test_title_marker_silent_when_unchanged(self):
        records = self._capture(lambda: normalize_media_title("Short Title", "keep"))
        assert not any("METADATA-TITLE-NORMALIZED" in record for record in records)

    def test_author_marker_emitted_when_changed(self):
        records = self._capture(lambda: normalize_media_author("line one\nline two"))
        assert any("METADATA-AUTHOR-NORMALIZED" in record for record in records)


class TestIdempotencyUnderTruncation:
    """The persist path normalizes twice (merge_metadata -> finalize), so
    normalize() must be a fixpoint for every input, including inputs whose
    truncation point lands inside or right next to an inline token."""

    CASES = [
        # truncation point lands inside a trailing hashtag run
        "\u8fd9\u662f\u4e00\u6bb5\u5f88\u957f\u7684\u5355\u884c\u6587\u6848\u7528\u4e8e\u6d4b\u8bd5\u622a\u65ad\u8fb9\u754c" * 3
        + " #\u8bdd\u9898\u6807\u7b7e\u4e00 #\u8bdd\u9898\u6807\u7b7e\u4e8c \u6b63\u6587\u7ee7\u7eed"
        + "\u7ee7\u7eed" * 20,
        # truncation point lands inside a URL
        "A" * 150 + " https://example.com/very/long/path " + "B" * 50,
        # truncation point lands inside a mention
        "A" * 150 + " @somebody-long-handle " + "B" * 50,
        # truncation point right after a hashtag
        "\u4e2d\u6587\u957f\u6807\u9898" * 30 + " #\u8bdd\u9898",
        # token right at the boundary, followed by more text
        "x" * 158 + "#tag more text after the boundary",
        # long token that alone blows the budget
        "Short " + "@" + "n" * 300,
        # CJK text with an inline URL
        "\u6d4b\u8bd5\u6807\u9898" * 40 + " https://example.com/" + "z" * 100,
    ]

    @pytest.mark.parametrize("title", CASES)
    def test_title_is_a_fixpoint(self, title):
        once = normalize_media_title(title, "")
        assert normalize_media_title(once[0], once[1]) == once

    @pytest.mark.parametrize("title", CASES)
    def test_output_stays_within_budget(self, title):
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert "\n" not in normalized

    def test_fixpoint_holds_with_existing_description(self):
        title = "A" * 150 + " https://example.com/very/long/path " + "B" * 50
        once = normalize_media_title(title, "existing body")
        assert normalize_media_title(once[0], once[1]) == once


class TestTrailingTokenBoundaries:
    """Only tokens with a whitespace/start-of-line left boundary are peeled."""

    @pytest.mark.parametrize(
        "title, expected",
        [
            # pure-number hashtag is a numbering, not a topic
            ("Podcast Episode #12", "Podcast Episode #12"),
            ("Episode #3", "Episode #3"),
            # mention glued to a word is not a mention
            ("Contact me@home", "Contact me@home"),
            # trailing hashtag with whitespace boundary is still peeled
            ("\u6807\u9898 #\u8bdd\u9898", "\u6807\u9898"),
            ("Daily update #one #two", "Daily update"),
            # '#' with no body is not a hashtag
            ("Learn C#", "Learn C#"),
            # mention with whitespace boundary is peeled
            ("Thanks @someone", "Thanks"),
            # URL with whitespace boundary is peeled
            ("Watch https://example.com/x", "Watch"),
            # in-sentence tokens survive
            ("contact @someone via #tag now", "contact @someone via #tag now"),
        ],
    )
    def test_token_boundary(self, title, expected):
        normalized, _ = normalize_media_title(title, "")
        assert normalized == expected
        assert normalize_media_title(normalized, "") == (normalized, "")


class TestGraphemeEdgeCases:
    def test_oversized_single_grapheme_is_dropped(self):
        # one grapheme cluster wider than the whole budget must not be emitted
        title = "A" + "\u200dB" * 200
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS

    def test_text_plus_huge_zwj_chain_stays_within_budget(self):
        title = "Text " + FAMILY_EMOJI * 40
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS

    def test_regional_indicator_pair_is_not_split(self):
        # 79 CJK units leave 0.5 units: a flag pair (1.0) cannot fit at all,
        # and half a flag pair must never be emitted
        title = "\u4e2d" * 79 + "\U0001F1E8\U0001F1F3" * 3
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        regional_indicators = [ch for ch in normalized if 0x1F1E6 <= ord(ch) <= 0x1F1FF]
        assert len(regional_indicators) % 2 == 0
