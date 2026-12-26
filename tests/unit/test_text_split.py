from src.video_transcript_api.utils.text_split import ends_with_sentence_boundary
from src.video_transcript_api.utils.text_split import is_sentence_boundary, smart_join_cjk
from src.video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer
from src.video_transcript_api.transcriber.paragraphize import paragraphize_segments


def test_boundary_edge_cases():
    assert not is_sentence_boundary("", 0)
    assert not is_sentence_boundary(".", -1)
    assert not is_sentence_boundary(".", 1)
    for text in ("0.9", "v2.0", "1.١", "1.１", "https://sum.zlxlabs.com/view/abc", "example.com", "e.g."):
        assert all(not is_sentence_boundary(text, i) for i, c in enumerate(text) if c == ".")
    for text in ("……", "wait..."):
        indices = [i for i, c in enumerate(text) if c in ".…"]
        assert [is_sentence_boundary(text, i) for i in indices] == [False] * (len(indices) - 1) + [True]
    for text in ("https://example.com.", "Hello.你好", "Hello.ｶﾀｶﾅ", "中文.中文"):
        assert is_sentence_boundary(text, text.rindex("."))
    assert ends_with_sentence_boundary('Done!\")  ')
    assert ends_with_sentence_boundary('中文。）」')
    assert ends_with_sentence_boundary('Dr.\")')
    assert smart_join_cjk(["Hello", "世界。", "你好", "world"]) == "Hello世界。你好world"
    assert smart_join_cjk(["hello", "world"]) == "hello world"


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


def test_abbreviations_honorific_etc_and_dotted_initials():
    for text, abbr in (
        ("Ask Mr. Smith.", "Mr."),
        ("Ask Dr. Jones.", "Dr."),
        ("see e.g. apples", "e.g."),
    ):
        dot_index = text.index(abbr) + len(abbr) - 1
        assert not is_sentence_boundary(text, dot_index)
    for text, abbr in (
        ("Hello, Dr.", "Dr."),
        ("Thanks, Mr.", "Mr."),
        ("See e.g. This matters.", "e.g."),
    ):
        dot_index = text.index(abbr) + len(abbr) - 1
        assert is_sentence_boundary(text, dot_index)
    for text in (
        "apples, etc.",
        "apples, etc. Next sentence.",
        "apples, etc.) Next",
        "苹果等 etc. 接下来",
    ):
        dot_index = text.index("etc.") + 3
        assert is_sentence_boundary(text, dot_index)
    assert ends_with_sentence_boundary("apples, etc.")
    for text in (
        "apples, etc. and more",
        "apples, etc.) and more",
        "apples, etc., more",
        "apples, etc. next sentence.",
    ):
        dot_index = text.index("etc.") + 3
        assert not is_sentence_boundary(text, dot_index)


def test_url_punctuation_is_not_a_sentence_boundary():
    url_query = "https://example.com/search?q=1&b=2"
    assert not is_sentence_boundary(url_query, url_query.index("?"))
    url_bang = "https://example.com/a!b"
    assert not is_sentence_boundary(url_bang, url_bang.index("!"))
    url_dot = "https://example.com/v1.0/a"
    assert not is_sentence_boundary(url_dot, url_dot.index(".0"))
    url_www = "www.example.com/a?b=1"
    assert not is_sentence_boundary(url_www, url_www.index("?"))
    bracketed = "(www.example.com/a?x=1)"
    assert not is_sentence_boundary(bracketed, bracketed.index("?"))
    cjk_url = "https://zh.wikipedia.org/wiki/人工智能?q=1&b=2!top"
    assert not is_sentence_boundary(cjk_url, cjk_url.index("?"))
    assert not is_sentence_boundary(cjk_url, cjk_url.index("!"))
    wiki_parens = "https://en.wikipedia.org/wiki/Python_(language)?x=1"
    assert not is_sentence_boundary(wiki_parens, wiki_parens.index("?"))
    semicolon_url = "https://example.com/a;jsessionid=1?q=1"
    assert not is_sentence_boundary(semicolon_url, semicolon_url.index("?"))
    comma_url = "https://example.com/a,b.html"
    assert not is_sentence_boundary(comma_url, comma_url.index(".html"))
    long_url = f"https://example.com/{'a' * 550}?q=1!b/v1.0/c"
    assert not is_sentence_boundary(long_url, long_url.index("?"))
    assert not is_sentence_boundary(long_url, long_url.index("!"))
    assert not is_sentence_boundary(long_url, long_url.index(".0"))
    cjk_after_q = "https://example.com/a请看?下一句"
    assert is_sentence_boundary(cjk_after_q, cjk_after_q.index("?"))
    cjk_after_dot = "https://example.com/a下一步.继续"
    assert is_sentence_boundary(cjk_after_dot, cjk_after_dot.index(".继"))
    assert is_sentence_boundary("Hello!你好", len("Hello"))
    trailing = "https://example.com."
    assert is_sentence_boundary(trailing, trailing.rindex("."))
    spaced = "https://example.com. Next"
    assert is_sentence_boundary(spaced, spaced.index(". "))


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
