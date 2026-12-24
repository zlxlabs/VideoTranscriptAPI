from video_transcript_api.downloaders.bilibili_subtitle import (
    select_subtitle_track,
    subtitle_quality_rejection,
)


def test_translation_track_is_not_selected():
    tracks = [
        {"lan": "ai-en", "type": 1, "ai_type": "1", "subtitle_url": "https://a"},
        {"lan": "ai-zh", "type": 1, "ai_type": 0, "subtitle_url": "https://b"},
    ]
    assert select_subtitle_track(tracks, "English title") == tracks[1]


def test_coverage_rejects_truncated_and_sparse_tracks():
    text = "这是足够多的中文内容" * 10
    truncated = [{"start_time": 0, "end_time": 120, "text": text}]
    sparse = [
        {"start_time": 0, "end_time": 2, "text": text},
        {"start_time": 290, "end_time": 295, "text": text},
    ]
    assert subtitle_quality_rejection(truncated, 300, "zh") == "M3_truncated"
    assert subtitle_quality_rejection(sparse, 300, "zh") == "M3_sparse"
    assert subtitle_quality_rejection(
        [{"start_time": 0, "end_time": 240, "text": text}], 300, "zh"
    ) is None
