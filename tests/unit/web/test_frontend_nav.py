"""Structural tests for first-batch frontend improvements: unified in-site
navigation, copy-content buttons and deep-read prompt buttons (with XSS
escape checks). Templates render via a plain Jinja2 environment pointed at
src/web/templates, independent of the app's FastAPI/config bootstrap.
"""

from pathlib import Path

import jinja2
from video_transcript_api.utils.rendering.i18n_jinja import install_i18n
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
TEMPLATES_DIR = PROJECT_ROOT / "src" / "web" / "templates"
STATIC_DIR = PROJECT_ROOT / "src" / "web" / "static"


def _jinja_env() -> jinja2.Environment:
    """Build a standalone Jinja2 environment mirroring the app's autoescape setting."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
    )
    install_i18n(env)
    return env


def _base_context(**overrides) -> dict:
    """Minimal context matching the fields views.py feeds into transcript.html."""
    ctx = {
        "title": "Sample Video Title",
        "author": "Sample Author",
        "url": "https://example.com/video/123",
        "created_at_display": "2026-07-11 10:00",
        "platform": "youtube",
        "summary_html": "<p>This is the summary body text.</p>",
        "calibrated_html": "<p>This is the calibrated transcript body text.</p>",
        "use_speaker_recognition": False,
        "view_token": "test-view-token-123",
        "ui_language": "zh-CN",
        "stats": {
            "original_length": 100,
            "calibrated_length": 90,
            "summary_length": 50,
        },
        "llm_config": None,
    }
    ctx.update(overrides)
    return ctx


class TestTranscriptTemplateRendersWithoutErrors:
    """transcript.html (extends base.html) must render for typical view states."""

    def test_renders_success_state_without_raising(self):
        env = _jinja_env()
        template = env.get_template("transcript.html")
        html = template.render(**_base_context())
        assert "<html" in html
        assert "</html>" in html

    def test_renders_with_empty_summary_without_raising(self):
        """summary_html falsy -> placeholder text path, must still render cleanly."""
        env = _jinja_env()
        template = env.get_template("transcript.html")
        html = template.render(**_base_context(summary_html=""))
        assert "总结处理中" in html

    def test_renders_without_view_token_without_raising(self):
        """No view_token -> quick-copy/export/recalibrate blocks are skipped."""
        env = _jinja_env()
        template = env.get_template("transcript.html")
        html = template.render(**_base_context(view_token=None))
        assert "<html" in html


class TestUnifiedNavigationInTranscriptPage:
    """base.html header must expose site-wide navigation links."""

    def _render(self, **overrides) -> str:
        env = _jinja_env()
        return env.get_template("transcript.html").render(**_base_context(**overrides))

    def test_contains_submit_task_link(self):
        html = self._render()
        assert 'href="/add_task_by_web"' in html
        assert "site-nav-link" in html

    def test_contains_history_page_link(self):
        html = self._render()
        # Versioned with the asset_v cache-busting token (?v=...).
        assert 'href="/static/history.html?v=' in html

    def test_nav_links_live_inside_site_nav_container(self):
        html = self._render()
        assert '<nav class="site-nav">' in html


class TestCopyContentButtonsInTranscriptPage:
    """Result page must offer a 'copy content' action for summary and calibrated text."""

    def _render(self, **overrides) -> str:
        env = _jinja_env()
        return env.get_template("transcript.html").render(**_base_context(**overrides))

    def test_summary_section_has_copy_button_targeting_its_block(self):
        html = self._render()
        assert 'data-copy-target="summary-content-block"' in html
        assert 'id="summary-content-block"' in html

    def test_calibrated_section_has_copy_button_targeting_its_block(self):
        html = self._render()
        assert 'data-copy-target="calibrated-content-block"' in html
        assert 'id="calibrated-content-block"' in html

    def test_copy_buttons_share_common_class_hook(self):
        html = self._render()
        assert html.count('class="recalibrate-btn copy-content-btn"') == 2

    def test_copy_button_hidden_when_summary_is_empty(self):
        """Placeholder summary text ('总结处理中') must not ship a copy button."""
        html = self._render(summary_html="")
        assert 'data-copy-target="summary-content-block"' not in html
        # The calibrated-text copy button must still be present.
        assert 'data-copy-target="calibrated-content-block"' in html

class TestDeepReadPromptButtonsInTranscriptPage:
    """Deep-read prompt buttons must be safe and require calibrated text."""

    def _render(self, **overrides) -> str:
        env = _jinja_env()
        return env.get_template("transcript.html").render(**_base_context(**overrides))

    def test_renders_one_button_per_configured_preset(self):
        html = self._render(
            deep_read_prompt_presets=[
                {
                    "label": "Read deeply",
                    "template": "Read the full transcript at {url}\n",
                },
                {"label": "Ask for details", "template": "Analyze {url}"},
            ]
        )

        assert html.count('class="quick-copy-btn deep-read-prompt-btn"') == 2
        assert "Read deeply" in html
        assert "Ask for details" in html
        assert 'data-path="/view/test-view-token-123?raw=calibrated&amp;lang=zh-CN"' in html
        assert "Read the full transcript at" in html
        assert "{url}" in html

    def test_buttons_are_hidden_without_calibrated_text(self):
        html = self._render(
            calibrated_html="",
            deep_read_prompt_presets=[
                {"label": "Read deeply", "template": "Read {url}"}
            ],
        )

        assert 'class="quick-copy-btn deep-read-prompt-btn"' not in html

    def test_template_text_cannot_break_out_of_button_markup(self):
        html = self._render(
            deep_read_prompt_presets=[
                {
                    "label": 'Quoted "label"',
                    "template": 'Read "quoted" <script>alert(1)</script> at {url}',
                }
            ]
        )

        assert "<script>alert(1)</script>" not in html
        assert 'title="Quoted &#34;label&#34;"' in html
        assert 'title="Quoted "label""' not in html
        assert "deep-read-prompt-btn" in html

    def test_apostrophe_and_focus_payload_cannot_break_template_attribute(self):
        html = self._render(
            deep_read_prompt_presets=[
                {
                    "label": "Read deeply",
                    "template": (
                        "Read user's notes' autofocus='autofocus' "
                        "onfocus='alert(1)' at {url}"
                    ),
                }
            ]
        )

        assert "data-template='&#34;" in html
        assert "' autofocus='" not in html
        assert "onfocus='alert(1)'" not in html
        assert "<button" in html


class TestIndexPageNavigation:
    """index.html (submit page) header must link to the history page and home."""

    @pytest.fixture(scope="class")
    def html(self) -> str:
        return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    def test_contains_history_link(self, html):
        assert 'href="/static/history.html"' in html

    def test_contains_site_nav_container(self, html):
        assert 'class="site-nav"' in html
        assert "site-nav-link" in html


class TestHistoryPageNavigation:
    """history.html header must gain a submit-task link alongside the existing home link."""

    @pytest.fixture(scope="class")
    def html(self) -> str:
        return (STATIC_DIR / "history.html").read_text(encoding="utf-8")

    def test_contains_submit_task_link(self, html):
        assert 'href="/add_task_by_web"' in html

    def test_still_contains_home_link(self, html):
        assert 'href="/"' in html

    def test_nav_links_share_class_convention_with_other_pages(self, html):
        assert "site-nav-link" in html
