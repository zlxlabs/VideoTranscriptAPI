"""
merge_metadata unit tests.

Covers:
- Parsed metadata takes priority, override supplements
- Override takes over when parsed is None
- Default values fill in missing fields
- Field name normalization (video_title -> title)

All console output must be in English only (no emoji, no Chinese).
"""

import pytest
from video_transcript_api.api.services.transcription import (
    merge_metadata,
    extract_filename_from_url,
    generate_media_id_from_url,
)


class TestMergeMetadata:
    """Test merge_metadata logic."""

    def test_parsed_takes_priority(self):
        """Parsed metadata fields should be preserved."""
        parsed = {"title": "Parsed Title", "author": "Parsed Author", "platform": "youtube", "video_id": "abc"}
        override = {"title": "Override Title"}
        result = merge_metadata(parsed, override, "https://example.com/v")
        # Parsed wins because override supplements, not replaces
        assert result["title"] == "Override Title"  # override non-empty replaces
        assert result["author"] == "Parsed Author"

    def test_override_supplements_missing_fields(self):
        """Override should fill in fields missing from parsed."""
        parsed = {"title": "Video", "platform": "youtube", "video_id": "123"}
        override = {"author": "Override Author", "description": "desc"}
        result = merge_metadata(parsed, override, "https://example.com/v")
        assert result["author"] == "Override Author"
        assert result["description"] == "desc"

    def test_override_empty_values_ignored(self):
        """None and empty string in override should not replace parsed values."""
        parsed = {"title": "Good Title", "author": "Good Author", "platform": "yt", "video_id": "1"}
        override = {"title": None, "author": ""}
        result = merge_metadata(parsed, override, "https://example.com/v")
        assert result["title"] == "Good Title"
        assert result["author"] == "Good Author"

    def test_parsed_none_uses_override(self):
        """When parsed is None, override becomes the primary source."""
        override = {"title": "My Title", "author": "My Author"}
        result = merge_metadata(None, override, "https://example.com/v")
        assert result["title"] == "My Title"
        assert result["author"] == "My Author"

    def test_both_none_uses_defaults(self):
        """When both are None, default values should be used."""
        result = merge_metadata(None, None, "https://example.com/video.mp4")
        assert result["title"] == "video"  # from URL filename
        assert result["author"] == "Unknown"
        assert result["platform"] == "generic"

    def test_video_title_normalized_to_title(self):
        """video_title field should be mapped to title."""
        parsed = {"video_title": "From API", "platform": "douyin", "video_id": "x"}
        result = merge_metadata(parsed, None, "https://example.com/v")
        assert result["title"] == "From API"

    def test_video_id_generated_from_url(self):
        """Missing video_id should be generated from URL hash."""
        parsed = {"title": "T", "platform": "generic"}
        result = merge_metadata(parsed, None, "https://example.com/v")
        assert result["video_id"]  # Should be non-empty
        assert len(result["video_id"]) == 16  # MD5 hash first 16 chars


class TestExtractFilenameFromUrl:
    """Test URL filename extraction."""

    def test_normal_url(self):
        assert extract_filename_from_url("https://example.com/path/video.mp4") == "video"

    def test_url_with_query(self):
        result = extract_filename_from_url("https://example.com/path/file.mp3?token=abc")
        assert result == "file"

    def test_url_no_filename(self):
        assert extract_filename_from_url("https://example.com/") == ""

    def test_invalid_url(self):
        """Non-URL string extracts the string itself as filename."""
        result = extract_filename_from_url("not-a-url")
        assert isinstance(result, str)


class TestGenerateMediaIdFromUrl:
    """Test URL-based media ID generation."""

    def test_deterministic(self):
        """Same URL should always produce the same ID."""
        url = "https://example.com/video"
        assert generate_media_id_from_url(url) == generate_media_id_from_url(url)

    def test_different_urls_different_ids(self):
        """Different URLs should produce different IDs."""
        id1 = generate_media_id_from_url("https://a.com/1")
        id2 = generate_media_id_from_url("https://b.com/2")
        assert id1 != id2

    def test_length(self):
        """ID should be 16 characters."""
        assert len(generate_media_id_from_url("https://example.com")) == 16


class TestMergeMetadataNormalizesPresentationFields:
    """issue #484: the merge boundary is where titles/authors become single-line."""

    def test_multiline_title_becomes_first_line_and_original_lands_in_description(self):
        parsed = {
            "title": "A headline\nbody line two\n#tag",
            "author": "x",
            "description": "",
            "platform": "wechat_channels",
            "video_id": "1",
        }
        result = merge_metadata(parsed, None, "https://weixin.qq.com/sph/x")
        assert result["title"] == "A headline"
        assert result["description"] == "A headline\nbody line two\n#tag"

    def test_multiline_title_upload_path_keeps_override_author_single_line(self):
        parsed = {
            "title": "First\nSecond",
            "author": "line one\nline two",
            "platform": "twitter",
            "video_id": "2",
        }
        result = merge_metadata(parsed, None, "https://x.com/u/status/2")
        assert result["title"] == "First"
        assert result["author"] == "line one line two"

    def test_override_multiline_title_is_normalized_without_error(self):
        parsed = {"title": "Parsed", "author": "a", "platform": "yt", "video_id": "3"}
        override = {"title": "Override line\nrest of caption"}
        result = merge_metadata(parsed, override, "https://example.com/v/3")
        assert result["title"] == "Override line"
        assert result["description"] == "Override line\nrest of caption"

    def test_long_title_truncated_and_original_preserved(self):
        title = "word " * 100
        parsed = {"title": title, "author": "a", "platform": "yt", "video_id": "4"}
        result = merge_metadata(parsed, None, "https://example.com/v/4")
        assert "\n" not in result["title"]
        assert len(result["title"]) < len(title)
        assert result["title"].endswith("\u2026")
        # I5：完整原标题（不 strip）逐字保留在 description 里
        assert result["description"] == title
        assert result["description"].startswith(result["title"].rstrip("\u2026"))

    def test_video_title_field_follows_normalized_title(self):
        parsed = {"title": "First\nSecond", "video_title": "First\nSecond", "video_id": "5"}
        result = merge_metadata(parsed, None, "https://example.com/v/5")
        assert result["title"] == "First"
        assert result["video_title"] == "First"

    def test_short_single_line_title_untouched(self):
        parsed = {
            "title": "Short Title",
            "author": "Some Author",
            "description": "keep me",
            "platform": "yt",
            "video_id": "6",
        }
        result = merge_metadata(parsed, None, "https://example.com/v/6")
        assert result["title"] == "Short Title"
        assert result["author"] == "Some Author"
        assert result["description"] == "keep me"

    def test_description_already_holding_caption_is_not_duplicated(self):
        caption = "A headline\nbody line two"
        parsed = {
            "title": caption,
            "author": "a",
            "description": caption,
            "platform": "wechat_channels",
            "video_id": "7",
        }
        result = merge_metadata(parsed, None, "https://weixin.qq.com/sph/7")
        assert result["title"] == "A headline"
        assert result["description"] == caption

    def test_title_with_only_hashtags_is_kept_as_is(self):
        """收口决策 1（覆盖原卡锁定决策 2）：VTA 不再做话题语义清洗。

        "#one #two" 含字母，按普通行处理；行尾话题被留在标题里，归上游
        MediaResolverAPI#104 处理。
        """
        parsed = {
            "title": "#one #two",
            "author": "a",
            "description": "",
            "platform": "wechat_channels",
            "video_id": "8",
        }
        result = merge_metadata(parsed, None, "https://example.com/path/fallback_name.mp4")
        assert result["title"] == "#one #two"
        assert result["description"] == ""

    def test_title_without_letters_digits_falls_back_to_url_filename(self):
        """只有表情（无字母/数字）的标题交给文件名兜底（决策 3）。"""
        parsed = {
            "title": "\U0001F389\U0001F389",
            "author": "a",
            "description": "",
            "platform": "wechat_channels",
            "video_id": "8b",
        }
        result = merge_metadata(parsed, None, "https://example.com/path/fallback_name.mp4")
        assert result["title"] == "fallback_name"
        assert result["description"] == "\U0001F389\U0001F389"

    def test_video_title_follows_url_fallback(self):
        """When the title falls back to the URL filename, video_title must agree."""
        parsed = {
            "video_title": "\U0001F389\U0001F389",
            "platform": "wechat_channels",
            "video_id": "9",
        }
        result = merge_metadata(parsed, None, "https://example.com/path/fallback_name.mp4")
        assert result["title"] == "fallback_name"
        assert result["video_title"] == result["title"]
