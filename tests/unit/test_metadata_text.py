"""写入边界归一化的不变式测试（issue #484）。

测试按模块 docstring 里的不变式编号组织，类名对应编号：

- I1 单行 / I2 限宽 / I3 簇完整 / I4 不动点 / I5 原文保留
- I6 合规输入不变 / I7 生产入口
- I8 编辑接口见 ``tests/unit/test_edit_metadata.py::TestSingleLineRejected``

本卡收口决策：VTA 只守格式底线，话题/提及/URL 的语义清洗归上游
MediaResolverAPI#104，所以行尾话题会留在标题里（``#话题`` 不被剥离）。

All console output must be in English only (no emoji, no Chinese in asserts
messages).
"""

import json
import random
import unicodedata
from pathlib import Path

import pytest
import regex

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
FLAG_CN = "\U0001F1E8\U0001F1F3"
# U+1100..U+1163 + U+11AB: decomposed Hangul syllable (jamo sequence)
JAMO = "\u1100\u1161\u11ab"

WECHAT_FIRST_LINE = "上集｜陈婧霏x小鹿x王越：人生只属于自己"
WECHAT_TAGS = [
    "#杭州万象城",
    "#香港故宫文化博物馆",
    "#万象在经纬之间",
    "#人间万象人文播客",
    "#杭州万象城16周年",
    "#陈婧霏",
    "#小鹿",
    "#王越",
]

# 生成器必须覆盖的形态（收口反馈点名）：多行、行尾/行内 #话题、#12.、
# 标题#话题#、me@home、URL、超长单行（中/英）、开头长串表情再接正文、ZWJ 链、
# 国旗、分解韩文、首尾空白与纯空白 description。
GENERATED_TITLES = [
    "A headline\nbody line two\nthird line",
    "Daily update #one #two",
    "标题 #话题",
    "Episode #12.",
    "标题#话题#",
    "Contact me@home",
    "Watch https://example.com/clip?id=1",
    "这是一段非常长的中文单行标题" * 12,
    "This is a very long English headline about podcasting and city life " * 5,
    PARTY_EMOJI * 60 + "正文随后",
    "Text " + FAMILY_EMOJI * 40,
    "中" * 79 + FLAG_CN * 3,
    JAMO * 60,
    "  padded title  ",
    "\n\n  \t\nReal Title\nmore",
    "",
    "   ",
]

GENERATED_DESCRIPTIONS = ["", "   ", " existing body ", "\n leading newline", "已有描述\n第二行"]


def _load_wechat_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _clusters(text: str) -> list[str]:
    return regex.findall(r"\X", text)


def _is_cluster_prefix(prefix: str, whole: str) -> bool:
    """``prefix`` 是否恰好是 ``whole`` 的字形簇前缀（I3 的判据）。"""
    whole_clusters = _clusters(whole)
    prefix_clusters = _clusters(prefix)
    return whole_clusters[: len(prefix_clusters)] == prefix_clusters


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
        assert display_width_units("中文") == 2.0

    def test_combining_mark_counts_zero(self):
        assert display_width_units("e\u0301") == 0.5

    def test_zwj_sequence_counts_bases_only(self):
        assert display_width_units(FAMILY_EMOJI) == 4.0


class TestI1SingleLine:
    @pytest.mark.parametrize(
        "separator",
        ["\n", "\r", "\v", "\f", "\u0085", "\u2028", "\u2029"],
    )
    def test_no_line_separator_survives(self, separator):
        normalized, _ = normalize_media_title(f"First{separator}Second", "")
        assert normalized == "First"

    @pytest.mark.parametrize("control", ["\x00", "\x07", "\x1b", "\x7f", "\x9b"])
    def test_no_control_char_survives(self, control):
        normalized, _ = normalize_media_title(f"Ti{control}tle", "")
        assert normalized == "Title"

    def test_author_is_single_line(self):
        assert normalize_media_author("line one\nline two") == "line one line two"
        assert "\u2028" not in normalize_media_author("a\u2028b")

    @pytest.mark.parametrize("title", GENERATED_TITLES)
    def test_generated_titles_are_single_line(self, title):
        normalized, _ = normalize_media_title(title, "")
        assert not (set(normalized) & {"\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029"})
        assert all(
            unicodedata.category(char) not in ("Cc", "Zl", "Zp") for char in normalized
        ), repr(normalized)
        assert normalize_media_author(title) is not None


class TestI2DisplayWidth:
    def test_long_cjk_truncated(self):
        normalized, _ = normalize_media_title("这是一段非常长的中文单行标题" * 12, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized.endswith("\u2026")

    def test_long_english_breaks_on_word_boundary(self):
        title = "This is a very long English headline about podcasting and city life " * 5
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        kept = normalized[:-1]
        assert title.startswith(kept)
        assert title[len(kept)] == " "
        assert not kept.endswith(" ")

    def test_oversized_single_cluster_is_dropped(self):
        normalized, _ = normalize_media_title("A" + "\u200dB" * 200, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS

    def test_long_author_truncated(self):
        author = normalize_media_author("作者" + "很长的名字" * 20)
        assert display_width_units(author) <= AUTHOR_MAX_UNITS
        assert author.endswith("\u2026")

    @pytest.mark.parametrize("title", GENERATED_TITLES)
    def test_generated_titles_fit_budget(self, title):
        normalized, _ = normalize_media_title(title, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS

    @pytest.mark.parametrize("title", GENERATED_TITLES)
    def test_generated_authors_fit_budget(self, title):
        assert display_width_units(normalize_media_author(title)) <= AUTHOR_MAX_UNITS

    def test_sentence_end_preferred_without_ellipsis(self):
        sentence = (
            "First sentence keeps going for a while so that it alone nearly "
            "fills the whole width budget. "
        )
        normalized, _ = normalize_media_title(sentence + "tail words that keep going " * 12, "")
        assert display_width_units(normalized) <= TITLE_MAX_UNITS
        assert normalized == sentence.strip()
        assert not normalized.endswith("\u2026")


class TestI3ClusterIntegrity:
    def test_zwj_family_emoji_not_split(self):
        title = "家庭" + FAMILY_EMOJI * 30
        normalized, _ = normalize_media_title(title, "")
        kept = normalized[:-1] if normalized.endswith("\u2026") else normalized
        assert _is_cluster_prefix(kept, title)
        assert not kept.endswith("\u200D")

    def test_flag_pair_not_split(self):
        title = "中" * 79 + FLAG_CN * 3
        normalized, _ = normalize_media_title(title, "")
        kept = normalized[:-1] if normalized.endswith("\u2026") else normalized
        assert _is_cluster_prefix(kept, title)
        regional_indicators = [ch for ch in normalized if 0x1F1E6 <= ord(ch) <= 0x1F1FF]
        assert len(regional_indicators) % 2 == 0

    def test_decomposed_hangul_not_split(self):
        title = "제목" + JAMO * 60
        normalized, _ = normalize_media_title(title, "")
        kept = normalized[:-1] if normalized.endswith("\u2026") else normalized
        assert _is_cluster_prefix(kept, title)
        assert display_width_units(normalized) <= TITLE_MAX_UNITS

    @pytest.mark.parametrize(
        "title",
        [
            "家庭" + FAMILY_EMOJI * 30,
            "中" * 79 + FLAG_CN * 3,
            "제목" + JAMO * 60,
            PARTY_EMOJI * 60 + "正文随后",
            "Text " + FAMILY_EMOJI * 40,
        ],
    )
    def test_kept_text_is_a_cluster_prefix(self, title):
        normalized, _ = normalize_media_title(title, "")
        kept = normalized[:-1] if normalized.endswith("\u2026") else normalized
        assert _is_cluster_prefix(kept, title)


class TestI4Fixpoint:
    @pytest.mark.parametrize("title", GENERATED_TITLES)
    @pytest.mark.parametrize("description", GENERATED_DESCRIPTIONS)
    def test_title_and_description_are_fixpoints(self, title, description):
        once = normalize_media_title(title, description)
        assert normalize_media_title(once[0], once[1]) == once

    @pytest.mark.parametrize("author", GENERATED_TITLES)
    def test_author_is_fixpoint(self, author):
        once = normalize_media_author(author)
        assert normalize_media_author(once) == once

    def test_random_inputs_are_fixpoints(self):
        alphabet = [
            "中", "文", "A", "b", " ", "#", "@", "话题", "http://x.y/z", FLAG_CN,
            "\u200d", PARTY_EMOJI, "\u2026", "\n", "\u2028", "1", ".", "#12.", "me@home", "C#",
            FAMILY_EMOJI, JAMO, "\t", "   ",
        ]
        rng = random.Random(20261212)
        for _ in range(300):
            title = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            description = rng.choice(GENERATED_DESCRIPTIONS)
            once = normalize_media_title(title, description)
            assert normalize_media_title(once[0], once[1]) == once
            assert display_width_units(once[0]) <= TITLE_MAX_UNITS

    def test_production_combination_is_stable(self):
        """merge_metadata → finalize 的输出再喂一次，结果不变（I4 后半）。"""
        url = "https://weixin.qq.com/sph/AOzokRxWHz"
        data = _load_wechat_fixture()["data"]
        first = _merge_and_finalize(data, url)
        second = finalize_presentation_metadata(
            downloader=None,
            url=url,
            metadata_override=None,
            title=first[0],
            author=first[1],
            description=first[2],
        )
        assert second == first


class TestI5OriginalPreserved:
    def test_original_written_verbatim_when_description_empty(self):
        title = "  Line one\nline two #tag  "
        normalized, description = normalize_media_title(title, "")
        assert normalized == "  Line one"
        assert description == title

    def test_original_prepended_before_existing_description(self):
        title = "Line one\nline two"
        normalized, description = normalize_media_title(title, "existing body ")
        assert normalized == "Line one"
        assert description == "Line one\nline two\n\nexisting body "

    def test_no_duplicate_when_description_contains_original_verbatim(self):
        title = "Line one\nline two"
        description_in = "Line one\nline two is the full caption."
        normalized, description = normalize_media_title(title, description_in)
        assert normalized == "Line one"
        assert description == description_in

    def test_whitespace_only_description_is_kept_verbatim(self):
        title = "Line one\nline two"
        normalized, description = normalize_media_title(title, "   ")
        assert normalized == "Line one"
        assert description == "Line one\nline two\n\n   "

    @pytest.mark.parametrize("description", GENERATED_DESCRIPTIONS)
    @pytest.mark.parametrize("title", GENERATED_TITLES)
    def test_input_description_is_substring_of_output(self, title, description):
        _, output_description = normalize_media_title(title, description)
        assert description in output_description


class TestI6CompliantInputUnchanged:
    @pytest.mark.parametrize(
        "title",
        [
            "Short Title",
            "已经合规的单行标题",
            "A headline with  double spaces",
            "  padded title  ",
            PARTY_EMOJI + " 标题",
            "标题 " + FAMILY_EMOJI,
            "x" * 159,
            "中" * 80,
        ],
    )
    def test_compliant_title_untouched(self, title):
        normalized, description = normalize_media_title(title, "  keep me  ")
        assert normalized == title
        assert description == "  keep me  "

    def test_compliant_author_untouched(self):
        assert normalize_media_author("Some Author") == "Some Author"
        assert normalize_media_author("作者名") == "作者名"


class TestNormalizeMediaAuthor:
    def test_short_author_untouched(self):
        assert normalize_media_author("Some Author") == "Some Author"

    def test_control_chars_removed(self):
        assert normalize_media_author("A\x07B") == "AB"

    def test_tab_becomes_single_space(self):
        assert normalize_media_author("A\tB") == "A B"

    def test_blank_author_stays_blank(self):
        assert normalize_media_author("   \n ") == ""
        assert normalize_media_author("") == ""


class TestI7ProductionEntry:
    """MRA fixture → downloader → merge_metadata → finalize_presentation_metadata.

    断言打在 finalize_presentation_metadata 的返回值上（不是 save_cache 参数）：
    finalize 是该写入边界上最后一个纯函数出口，缓存写入链路上的每个调用方都直接
    使用它的返回值。
    """

    def test_resolver_caption_normalized_end_to_end(self):
        data = _load_wechat_fixture()["data"]
        title, author, description = _merge_and_finalize(
            data, "https://weixin.qq.com/sph/AOzokRxWHz"
        )
        assert title == WECHAT_FIRST_LINE
        assert author == "人间万象播客"
        assert description == data["title"]
        for tag in WECHAT_TAGS:
            assert tag in description

    def test_description_override_keeps_original_caption(self):
        data = _load_wechat_fixture()["data"]
        url = "https://weixin.qq.com/sph/AOzokRxWHz"
        merged = _merged_metadata(data, url)
        title, _author, description = finalize_presentation_metadata(
            downloader=None,
            url=url,
            metadata_override={"description": "Operator picked this summary"},
            title=merged["title"],
            author=merged["author"],
            description=merged["description"],
        )
        assert title == WECHAT_FIRST_LINE
        assert "Operator picked this summary" in description
        assert data["title"] in description

    def test_downloader_stays_raw(self):
        data = _load_wechat_fixture()["data"]
        downloader = _build_downloader(data)
        metadata = downloader.get_metadata("https://weixin.qq.com/sph/AOzokRxWHz")
        assert metadata.title == data["title"]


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


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _build_downloader(data: dict) -> MediaResolverDownloader:
    downloader = MediaResolverDownloader()
    downloader._resolver_netloc = "resolver.local:8000"
    downloader._resolver_api_key = "secret-key"
    downloader.client = _FakeResolverClient(data)
    return downloader


def _merged_metadata(data: dict, url: str) -> dict:
    metadata = _build_downloader(data).get_metadata(url)
    parsed_metadata = {
        "video_id": metadata.video_id,
        "video_title": metadata.title,
        "title": metadata.title,
        "author": metadata.author,
        "description": metadata.description,
        "platform": metadata.platform,
    }
    return merge_metadata(parsed_metadata, None, url)


def _merge_and_finalize(data: dict, url: str) -> tuple[str, str, str]:
    merged = _merged_metadata(data, url)
    return finalize_presentation_metadata(
        downloader=None,
        url=url,
        metadata_override=None,
        title=merged["title"],
        author=merged["author"],
        description=merged["description"],
    )
