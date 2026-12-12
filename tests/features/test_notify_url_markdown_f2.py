from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup

from video_transcript_api.utils import outbound_request_policy
from video_transcript_api.utils.notifications import wechat
from video_transcript_api.utils.notifications.channel import _clean_url
from video_transcript_api.utils.rendering.markdown_renderer import render_markdown_to_html


BILIBILI_URLS = ["https://www.bilibili.com/video/BV1xx", "https://b23.tv/BV1xx"]


@pytest.mark.parametrize("url", BILIBILI_URLS, ids=["video", "short-link"])
def test_bilibili_notification_url_keeps_only_page(url):
    assert _clean_url(f"{url}?p=3&spm_id_from=abc") == f"{url}?p=3"
    assert _clean_url(f"{url}?spm_id_from=abc&pp=3#chapter&p=9") == url


@pytest.mark.parametrize("url", BILIBILI_URLS, ids=["video", "short-link"])
def test_wechat_sends_clean_bilibili_page_link(monkeypatch, url):
    notifier = Mock()
    monkeypatch.setattr(wechat, "_global_wecom_notifier", notifier)
    monkeypatch.setattr(wechat, "_get_risk_control", lambda: None)
    monkeypatch.setattr(outbound_request_policy, "assert_official_webhook", lambda _url: None)
    webhook = "https://example.com/wecom"

    assert wechat.send_long_text_wechat(
        "Video", f"{url}?p=3&spm_id_from=abc", "Transcript",
        webhook=webhook, skip_content_type_header=True,
    )

    notifier.send_markdown.assert_called_once_with(
        webhook_url=webhook, content=f"## Video\n\n{url}?p=3\n\nTranscript\n", async_send=True,
    )


@pytest.mark.parametrize("marker, other", [("`", "~"), ("~", "`")], ids=["backtick", "tilde"])
def test_markdown_preserves_fenced_code_and_repairs_outside_table(marker, other):
    fence = marker * 4
    code = f"{other * 3}\n{marker * 3}\n    {fence}\n    a | b | c\n"
    source = f"{fence}\n{code}{fence}\n    | Header |\n    | --- |\n    | Value |\n"

    rendered = BeautifulSoup(render_markdown_to_html(source), "html.parser")

    assert rendered.select_one("pre code").get_text() == code
    assert rendered.select_one("table th").get_text() == "Header"
    assert rendered.select_one("table td").get_text() == "Value"
