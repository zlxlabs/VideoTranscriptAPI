"""Pure stdlib time-string parsing shared by utils and transcriber.

Lives in ``utils`` with zero internal package dependencies so callers such as
``utils.llm_status`` and ``utils.rendering.dialog_renderer`` do not import
``transcriber.segments`` (which initializes ``transcriber/__init__.py``).
"""

import math
import re
from typing import Any, Optional

# "HH:MM:SS"/"MM:SS" non-final components (hours/minutes): digits only,
# rejecting floats ("0.5"), scientific notation ("1e2"), and underscores ("1_0").
_CLOCK_INTEGER_COMPONENT_PATTERN = re.compile(r"\d+")
# Final component (seconds): digits with optional fractional seconds.
_CLOCK_SECONDS_COMPONENT_PATTERN = re.compile(r"\d+(\.\d+)?")


def parse_time_to_seconds(value: Any) -> Optional[float]:
    """Parse common time representations into non-negative finite seconds.

    Accepts int/float, numeric strings (e.g. ``"12.5"``), and ``"HH:MM:SS"`` /
    ``"MM:SS"`` strings. Returns ``None`` for invalid, negative, boolean, or
    non-finite values without raising.
    """
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except OverflowError:
            return None
        return seconds if math.isfinite(seconds) and seconds >= 0 else None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None

        if ":" in text:
            parts = [p.strip() for p in text.split(":")]
            if len(parts) not in (2, 3):
                return None
            for idx, part in enumerate(parts):
                is_seconds_component = idx == len(parts) - 1
                component_pattern = (
                    _CLOCK_SECONDS_COMPONENT_PATTERN
                    if is_seconds_component
                    else _CLOCK_INTEGER_COMPONENT_PATTERN
                )
                if not component_pattern.fullmatch(part):
                    return None
            try:
                numbers = [float(p) for p in parts]
            except ValueError:
                return None
            if not all(math.isfinite(n) for n in numbers):
                return None
            if len(numbers) == 2:
                hours = 0.0
                minutes, seconds_part = numbers
                if not (seconds_part < 60):
                    return None
            else:
                hours, minutes, seconds_part = numbers
                if not (minutes < 60 and seconds_part < 60):
                    return None
            total = hours * 3600 + minutes * 60 + seconds_part
            return total if math.isfinite(total) and total >= 0 else None

        try:
            seconds = float(text)
        except ValueError:
            return None
        return seconds if math.isfinite(seconds) and seconds >= 0 else None

    return None
