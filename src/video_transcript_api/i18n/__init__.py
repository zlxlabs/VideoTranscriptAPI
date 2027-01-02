"""User-visible interface text catalogs (i18n core).

One global ``language`` config key (top-level, values ``zh-CN`` / ``en``,
default ``zh-CN``) selects the catalog. ``t(key, **kwargs)`` renders a message
from that catalog; ``get_language()`` reports the effective language.

Contract for consumers (C3/C4/C5) -- these names are frozen:

* ``SUPPORTED_LANGUAGES``: tuple of supported language tags.
* ``DEFAULT_LANGUAGE``: tag used when the config has no ``language`` key.
* ``get_language() -> str``: the effective language, validated on every call.
* ``t(key, **kwargs) -> str``: text for ``key`` with ``str.format`` style named
  placeholders. An unknown key raises ``KeyError`` -- there is deliberately no
  fallback to the key itself and no fallback to another language, so a missing
  translation fails loudly instead of shipping a half-English UI.

Adding a language
-----------------
1. Add ``locales/<tag>.json`` next to the existing catalogs, UTF-8 encoded,
   with the same flat dot-separated keys (``{"web.nav.history": "History"}``).
   The key set must match the other catalogs exactly -- tests/unit/i18n
   compares them.
2. Append ``<tag>`` to ``SUPPORTED_LANGUAGES``.

Catalogs are loaded once per language on first use and cached in-process; they
are read-only data, so there is no reset hook. Changing the language at runtime
only requires changing the config value, not clearing this cache.
"""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from ..utils.language import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES, validate_language

_LOCALES_DIR = Path(__file__).resolve().parent / "locales"

# Loaded catalogs, keyed by language tag. Read-only after first load.
_catalogs: dict[str, dict[str, str]] = {}

# Only public view requests bind this value. ContextVar isolates async requests
# and is copied into asyncio.to_thread workers used by the renderer.
_ui_language: ContextVar[str | None] = ContextVar("vta_ui_language", default=None)


def get_language() -> str:
    """Return the validated global language from the loaded configuration.

    The value is re-validated on every call (a tuple membership check), so a
    config mutated after load still cannot silently select an unknown catalog.

    Raises:
        ValueError: the configured language is not supported.
    """
    # Imported lazily: utils.logging.logger is the config loader entry point,
    # and keeping this import inside get_language() avoids eager config loading
    # when callers only import i18n symbols.
    from ..utils.logging.logger import load_config

    return validate_language(load_config().get("language", DEFAULT_LANGUAGE))


def get_ui_language() -> str:
    """Return request UI language, or the configured language outside a view."""
    language = _ui_language.get()
    return get_language() if language is None else language


def resolve_requested_language(language: str | None) -> str:
    """Resolve an optional public-page language without changing site config."""
    return get_language() if language is None else validate_language(language)


@contextmanager
def ui_language_scope(language: str):
    """Bind translations to one request and restore the prior value on exit."""
    token = _ui_language.set(validate_language(language))
    try:
        yield
    finally:
        _ui_language.reset(token)


def _catalog(language: str) -> dict[str, str]:
    """Return the catalog for ``language``, loading it on first use."""
    catalog = _catalogs.get(language)
    if catalog is None:
        path = _LOCALES_DIR / f"{language}.json"
        with path.open("r", encoding="utf-8") as handle:
            catalog = json.load(handle)
        _catalogs[language] = catalog
    return catalog


def t(key: str, **kwargs: Any) -> str:
    """Return the text for ``key`` in the current language.

    Args:
        key: flat dot-separated catalog key, e.g. ``"common.language_name"``.
        **kwargs: values for ``str.format`` style named placeholders.

    Returns:
        The rendered text.

    Raises:
        KeyError: ``key`` is absent from the catalog, or a placeholder in the
            template has no matching keyword argument.
    """
    return translate_catalog_text(get_ui_language(), key, **kwargs)


def translate_catalog_text(catalog_language: str, key: str, **kwargs: Any) -> str:
    """Render one catalog string in an explicit language, independent of UI scope."""
    catalog_language = validate_language(catalog_language)
    try:
        template = _catalog(catalog_language)[key]
    except KeyError:
        raise KeyError(
            f"missing i18n key {key!r} for language {catalog_language!r}"
        ) from None
    return template.format(**kwargs)


def web_catalog_script(language: str) -> str:
    """Return the ``/i18n.js`` payload for ``language``.

    Uses the in-process catalog cache. Only ``web.*`` keys are exported.
    """
    language = validate_language(language)
    web_catalog = {
        key: value
        for key, value in _catalog(language).items()
        if key.startswith("web.")
    }
    return (
        "window.__VTA_LANG__ = "
        + json.dumps(language, ensure_ascii=False)
        + ";\nwindow.I18N = "
        + json.dumps(web_catalog, ensure_ascii=False)
        + ";\n"
    )
