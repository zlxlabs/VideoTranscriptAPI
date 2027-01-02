"""Pure language constants and validation shared across i18n and utils.

Lives in ``utils`` (below ``i18n``) so ``utils.logging.logger`` can validate
the ``language`` config key without triggering ``i18n/__init__.py``.
"""

from typing import Any

#: Language used when the config has no ``language`` key (all existing
#: deployments predate the key and must keep their current Chinese output).
DEFAULT_LANGUAGE = "zh-CN"

#: Every language that has a catalog in ``locales/``.
SUPPORTED_LANGUAGES = ("zh-CN", "en")


def validate_language(value: Any) -> str:
    """Return ``value`` if it is a supported language tag, else raise.

    The error message always lists the legal values, because the only way a
    user sees it is a startup failure on a typo in their config file.

    Raises:
        ValueError: ``value`` is not one of ``SUPPORTED_LANGUAGES``.
    """
    if not isinstance(value, str) or value not in SUPPORTED_LANGUAGES:
        supported = ", ".join(SUPPORTED_LANGUAGES)
        raise ValueError(
            f"unsupported language {value!r}: supported values are {supported}"
        )
    return value
