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
    for token in ("0.9", "v2.0", "example.com", "e.g."):
        assert not any(is_sentence_boundary(token, i) for i in range(len(token)))
    assert ends_with_sentence_boundary('中文。"')
    assert not ends_with_sentence_boundary("Dr.")
    assert smart_join_cjk(["第一句。", "第二句。", "English", "words"]) == "第一句。第二句。English words"


def test_unicode_ellipsis_only_breaks_at_final_char():
    from src.video_transcript_api.utils.text_split import ends_with_sentence_boundary, is_sentence_boundary

    assert not is_sentence_boundary("……", 0)
    assert is_sentence_boundary("……", 1)
    sample = "然后……接下来"
    assert not is_sentence_boundary(sample, 2)
    assert is_sentence_boundary(sample, 3)
    assert ends_with_sentence_boundary("然后……")

    r = DialogRenderer()
    long_text = "这是一段用于触发智能分段的中文句子。" * 8 + "然后……接下来继续描述更多内容。"
    out = r.smart_paragraph_split(long_text)
    assert "……" in out
    assert "… …" not in out


def test_ascii_ellipsis_terminal_boundary():
    from src.video_transcript_api.utils.text_split import ends_with_sentence_boundary, is_sentence_boundary

    assert not is_sentence_boundary("...", 0)
    assert not is_sentence_boundary("...", 1)
    assert is_sentence_boundary("...", 2)

    assert not is_sentence_boundary("wait...", 4)
    assert not is_sentence_boundary("wait...", 5)
    assert is_sentence_boundary("wait...", 6)
    assert ends_with_sentence_boundary("wait...")

    assert not is_sentence_boundary("中文...", 2)
    assert not is_sentence_boundary("中文...", 3)
    assert is_sentence_boundary("中文...", 4)
    assert ends_with_sentence_boundary("中文...")

    assert not any(is_sentence_boundary("wait...go", i) for i in range(len("wait...go")))


def test_ascii_period_before_cjk_is_sentence_boundary():
    from src.video_transcript_api.utils.text_split import is_sentence_boundary

    assert is_sentence_boundary("Hello.你好", 5)
    for token in ("0.9", "v2.0", "example.com"):
        assert not any(is_sentence_boundary(token, i) for i in range(len(token)))
    assert not is_sentence_boundary("Dr.你好", 2)


def test_nonascii_token_periods_stay_protected():
    from src.video_transcript_api.utils.text_split import is_sentence_boundary

    for token in ("1.١", "1.１", "Ａ.Ｂ", "café.öff"):
        assert not any(is_sentence_boundary(token, i) for i in range(len(token)))
    assert is_sentence_boundary("Hello.你好", 5)
    assert is_sentence_boundary("Hello.ｶﾀｶﾅ", 5)
    assert is_sentence_boundary("Hello.こんにちは", 5)
    for token in ("https://example.中国", "www.example.한국", "例え.日本", "예시.한국", "测试.中国",
                  "http://例え.日本/a", "1.١", "1.１", "Ａ.Ｂ", "café.öff"):
        assert not any(is_sentence_boundary(token, i) for i in range(len(token))), token
