"""Regression: angle-bracket text must survive Markdown rendering.

Code-like fragments outside fenced code must stay visible after the
Markdown-to-HTML boundary. Raw HTML pass-through is disabled; the
sanitizer remains the last boundary.

All console output must be in English only (no emoji, no Chinese).
"""

import pytest
from bs4 import BeautifulSoup

from video_transcript_api.utils.rendering.markdown_renderer import (
    render_markdown_to_html,
)


def _visible_text(markdown_text: str) -> str:
    return BeautifulSoup(
        render_markdown_to_html(markdown_text), "html.parser"
    ).get_text()


def test_generic_angle_brackets_stay_visible():
    rendered = _visible_text("vector<int> and Map<String,Integer> stay")
    assert "vector<int>" in rendered
    assert "Map<String,Integer>" in rendered
    html = render_markdown_to_html(
        "[mail](mailto:person@example.com) [web](https://example.com)"
    )
    soup = BeautifulSoup(html, "html.parser")
    assert [link.get("href") for link in soup.find_all("a")] == [
        "mailto:person@example.com", "https://example.com"
    ]


def test_include_directive_stays_visible():
    rendered = _visible_text("see #include <stdio.h> remains after the hash")
    assert "#include <stdio.h>" in rendered
    assert "remains after the hash" in rendered


def test_unbalanced_angle_brackets_stay_visible():
    rendered = _visible_text("a<b and c>d")
    assert "a<b and c>d" in rendered


def test_fenced_code_keeps_angle_brackets():
    source = "```\nvector<int> x;\n```"
    rendered = _visible_text(source)
    assert "vector<int> x;" in rendered


def test_table_cell_keeps_angle_brackets():
    source = "| name | kind |\n| --- | --- |\n| vector<int> | value |"
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("table") is not None
    assert "vector<int>" in soup.get_text()


def test_heading_list_and_emphasis_still_render():
    source = "## Section\n\n- **item** one\n- item two"
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("h2") is not None
    assert soup.find("ul") is not None
    assert soup.find("strong") is not None
    assert "item one" in soup.get_text()


def test_emoji_shortcode_stays_visible_without_remote_image():
    html = render_markdown_to_html("mood :smile: today")
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("img") is None
    assert ":smile:" not in soup.get_text()
    assert "mood" in soup.get_text()
    assert "today" in soup.get_text()


def test_raw_markup_is_not_executed_as_html():
    html = render_markdown_to_html(
        '<script>alert(1)</script> <img src="https://cdn.example/a.png"> tail'
    )
    lowered = html.lower()
    assert "<script" not in lowered
    assert "<img" not in lowered
    assert "tail" in BeautifulSoup(html, "html.parser").get_text()


def test_heading_keeps_id_and_body_does_not():
    html = render_markdown_to_html("## Named heading\n\nplain paragraph")
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h2")
    paragraph = soup.find("p")
    assert heading is not None and heading.get("id")
    assert paragraph is not None and not paragraph.get("id")


def test_markdown_images_keep_local_and_show_remote_alt(monkeypatch):
    monkeypatch.setattr("video_transcript_api.utils.rendering.markdown_renderer.get_base_url",
                        lambda: "https://site.example:443/app/view?lang=en")
    source = ('![local](/images/a.png) ![relative](images/b.png) '
              '![same](https://SITE.example/images/c.png) '
              '![scheme](http://site.example/images/h.png) '
              '![port](https://site.example:444/images/d.png) '
              '![remote <alt>](https://cdn.example/a.png) '
              '![network](//cdn.example/a.png)')
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert [image.get("src") for image in soup.find_all("img")] == [
        "/images/a.png", "images/b.png", "https://SITE.example/images/c.png"
    ]
    assert "scheme" in soup.get_text()
    assert "remote <alt>" in soup.get_text()
    assert "network" in soup.get_text()
    assert "port" in soup.get_text()
    assert "remote &lt;alt&gt;" in html


def test_malformed_image_url_renders_alt_text_instead_of_failing(monkeypatch):
    monkeypatch.setattr("video_transcript_api.utils.rendering.markdown_renderer.get_base_url",
                        lambda: "https://site.example/app/view")
    source = ('![broken <host>](http://[::1) tail **bold** text '
              '![broken <port>](https://site.example:bad/a.png) end')
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("img") is None
    assert soup.find("strong") is not None
    text = soup.get_text()
    assert "broken <host>" in text
    assert "broken <port>" in text
    assert "tail" in text and "end" in text
    assert "broken &lt;host&gt;" in html
    assert "broken &lt;port&gt;" in html


def test_protocol_relative_image_renders_alt_text_as_external(monkeypatch):
    monkeypatch.setattr("video_transcript_api.utils.rendering.markdown_renderer.get_base_url",
                        lambda: "https://site.example/app/view")
    source = ('![same <alt>](//SITE.example/images/e.png) '
              '![other](//cdn.example/a.png) '
              '![port](//site.example:444/images/f.png) '
              '![triple](///site.example/images/g.png)')
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("img") is None
    text = soup.get_text()
    assert "same <alt>" in text
    assert "other" in text
    assert "port" in text
    assert "triple" in text
    assert "same &lt;alt&gt;" in html


@pytest.mark.parametrize(
    "bad_base_url",
    [
        "https://[::1",
        "https://site.example:bad/app",
    ],
)
def test_malformed_base_url_treats_absolute_images_as_external(monkeypatch, bad_base_url):
    monkeypatch.setattr(
        "video_transcript_api.utils.rendering.markdown_renderer.get_base_url",
        lambda: bad_base_url,
    )
    source = (
        '![local](/images/a.png) '
        '![abs <alt>](https://site.example/images/b.png) '
        '![proto](//site.example/images/c.png) '
        '**bold**'
    )
    html = render_markdown_to_html(source)
    soup = BeautifulSoup(html, "html.parser")
    assert [image.get("src") for image in soup.find_all("img")] == ["/images/a.png"]
    assert soup.find("strong") is not None
    text = soup.get_text()
    assert "abs <alt>" in text
    assert "proto" in text
    assert "abs &lt;alt&gt;" in html
