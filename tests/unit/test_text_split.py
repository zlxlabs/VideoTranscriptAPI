from src.video_transcript_api.utils.text_split import is_sentence_boundary, smart_join_cjk
from src.video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer
from src.video_transcript_api.transcriber.paragraphize import paragraphize_segments


def test_sentence_boundaries_and_join():
    for text in ("0.9", "v2.0", "1.١", "1.１", "example.com", "e.g."):
        for i, ch in enumerate(text):
            if ch == ".":
                assert not is_sentence_boundary(text, i)
    for text in ("Hello.你好", "中文.中文", "Hello.ｶﾀｶﾅ", "https://example.com."):
        assert is_sentence_boundary(text, text.rindex("."))
    assert not is_sentence_boundary("……", 0)
    assert is_sentence_boundary("……", 1)
    assert smart_join_cjk(["中文。", "中文"]) == "中文。中文"


def test_render_escape_and_plain_mode():
    renderer = DialogRenderer()
    text = "A long sentence " * 8 + "It's O'Reilly &quot; <script>alert(1)</script>"
    result = renderer._render_from_structured_data("", structured_data={"dialogs": [{"text": text}]})
    assert "It&#x27;s" in result and "&amp;quot;" in result
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in result
    renderer.smart_paragraph_split = lambda text: (_ for _ in ()).throw(AssertionError())
    result = renderer._render_from_structured_data("", structured_data={"mode": "plain_structured", "dialogs": [{"text": "one\ntwo\n\nthree"}]})
    assert "one<br>two</p><p class=\"paragraph-break\">three" in result


def test_secondary_pause_and_hard_limit():
    segments = [{"text": "字" * 10, "start_time": i * 1.3, "end_time": i * 1.3 + 1} for i in range(8)]
    result = paragraphize_segments(segments, target_chars=20, hard_max_chars=40)
    assert len(result) >= 2
    assert all(len(p["text"]) <= 40 for p in result)
