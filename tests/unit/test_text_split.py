from src.video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer
from src.video_transcript_api.transcriber.paragraphize import paragraphize_segments


def test_raw_render_escaping_and_plain_mode():
    r = DialogRenderer()
    text = ("中文句子。" * 30) + "0.9 v2.0 https://sum.zlxlabs.com/view/abc e.g. ... It's <script>alert(1)</script> &quot;"
    assert "0.9" in r.smart_paragraph_split(text)
    html = r._render_from_structured_data("", structured_data={"mode": "plain_structured", "dialogs": [{"text": text}]})
    assert "paragraph-break" not in html
    assert "&#x27;" in html and "&lt;script&gt;" in html and "&amp;quot;" in html


def test_secondary_pause_before_limit():
    segments = [{"text": "甲" * 10, "start_time": i * 2, "end_time": i * 2 + (1.5 if i == 2 else 1.9)} for i in range(8)]
    paragraphs = paragraphize_segments(segments, target_chars=20, hard_max_chars=50)
    assert len(paragraphs[0]["text"]) == 30
    assert "".join(p["text"] for p in paragraphs) == "甲" * 80


def test_shared_boundaries_and_join():
    from src.video_transcript_api.utils.text_split import is_sentence_boundary, ends_with_sentence_boundary, smart_join_cjk
    for token in ("0.9", "v2.0", "example.com", "e.g.", "..."):
        assert not any(is_sentence_boundary(token, i) for i in range(len(token)))
    assert ends_with_sentence_boundary('中文。"')
    assert not ends_with_sentence_boundary("Dr.")
    assert smart_join_cjk(["第一句。", "第二句。", "English", "words"]) == "第一句。第二句。English words"
