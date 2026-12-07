"""Load-order contracts for shared browser auth scripts and the K2 legacy
credential closed set on the transcript template. Behavior mirrors of
app.js/auth-storage.js/history/sw live in src/web/tests/ (Vitest) now.
"""

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[3]
INDEX_HTML = PROJECT_ROOT / "src" / "web" / "static" / "index.html"
BASE_HTML = PROJECT_ROOT / "src" / "web" / "templates" / "base.html"
TRANSCRIPT_HTML = PROJECT_ROOT / "src" / "web" / "templates" / "transcript.html"


def test_homepage_loads_auth_storage_before_app():
    html = INDEX_HTML.read_text(encoding="utf-8")
    auth_position = html.index('/static/js/auth-storage.js')
    app_position = html.index('/static/js/app.js')
    assert auth_position < app_position


def test_base_loads_versioned_auth_before_page_extra_scripts():
    source = BASE_HTML.read_text(encoding="utf-8")
    auth_position = source.index('/static/js/auth-storage.js?v=')
    extra_position = source.index('{% block extra_js %}')
    assert auth_position < extra_position


def test_transcript_loads_versioned_controller_after_shared_auth():
    source = TRANSCRIPT_HTML.read_text(encoding="utf-8")
    assert '/static/js/transcript-protected-action.js?v=' in source
    assert source.index('/static/js/transcript-protected-action.js?v=') > source.index('{% block extra_js %}')
    assert 'var transcriptViewToken = {{ view_token|tojson }};' in source


def test_transcript_removes_private_credential_and_handwritten_polling_paths():
    source = TRANSCRIPT_HTML.read_text(encoding="utf-8")
    for legacy in (
        "recalibrateApiKey",
        "resummarizeApiKey",
        "generateNotesApiKey",
        "localStorage.setItem('api_key'",
        "function pollTask",
        "fetch('/api/recalibrate'",
        "fetch('/api/resummarize'",
        "fetch('/api/generate_notes'",
        ".innerHTML",
    ):
        assert legacy not in source
