"""Publish a sensitive-word snapshot only when every source succeeds.

The cache file is a real publish boundary: tests read the bytes back from a
temporary directory. Network access is stubbed; the two word lists are local
fixture files.
"""

import os
import threading
from pathlib import Path

import pytest
import requests
from loguru import logger as loguru_logger
from unittest.mock import MagicMock, patch

import src.video_transcript_api.risk_control as risk_control
from src.video_transcript_api.risk_control.sensitive_words_manager import (
    SensitiveWordsManager,
)
from src.video_transcript_api.risk_control.text_sanitizer import TextSanitizer

SOURCE_A = "https://fixtures.invalid/wordlist-a.txt"
SOURCE_B = "https://fixtures.invalid/wordlist-b.txt"
SYNTHETIC = "synthcoverword"
INCOMPLETE = "wordlist-refresh-incomplete"
EMPTY_SNAPSHOT = "risk-control-word-snapshot-empty"
UNMARKED = "wordlist-cache-unmarked"
SNAPSHOT_MARK = "# vta-wordlist-snapshot 1"


def _response(text: str) -> MagicMock:
    response = MagicMock()
    response.text = text
    response.raise_for_status = MagicMock()
    return response


def _reset_risk_control() -> None:
    risk_control._words_manager = None
    risk_control._text_sanitizer = None


class _LocalSources:
    """Serve two on-disk word lists, with per-URL failure and text overrides."""

    def __init__(self, source_dir: Path):
        self.source_dir = source_dir
        self.down: set[str] = set()
        self.override: dict[str, str] = {}

    def fail(self, url: str) -> None:
        self.down.add(url)

    def set_text(self, url: str, text: str) -> None:
        self.override[url] = text

    def get(self, url: str, timeout: int = 30, **_kwargs: object) -> MagicMock:
        del timeout
        if url in self.down:
            raise requests.exceptions.ConnectionError(f"source down: {url}")
        if url in self.override:
            return _response(self.override[url])
        name = "a.txt" if url == SOURCE_A else "b.txt"
        return _response((self.source_dir / name).read_text(encoding="utf-8"))


class _MidWriteFailure:
    """File object whose write raises after the destination has been opened."""

    def __init__(self, raw, attempts: dict):
        self._raw = raw
        self._attempts = attempts

    def write(self, data: str) -> int:
        self._attempts["writes"] += 1
        if data:
            prefix = data[:1]
            self._raw.write(prefix)
            self._raw.flush()
            self._attempts["bytes_written"] = self._attempts.get("bytes_written", 0) + len(prefix)
        raise OSError("mid-write failure")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._raw.close()
        return False


@pytest.fixture
def wordlist_dir(tmp_path: Path):
    cache = tmp_path / "cache" / "sensitive_words.txt"
    source_dir = tmp_path / "sources"
    source_dir.mkdir()
    (source_dir / "a.txt").write_text(
        f"{SYNTHETIC}\nsharedword\n",
        encoding="utf-8",
    )
    (source_dir / "b.txt").write_text(
        "secondword\nsharedword\n",
        encoding="utf-8",
    )
    _reset_risk_control()
    yield cache, _LocalSources(source_dir)
    _reset_risk_control()


@pytest.fixture
def warnings():
    records: list[str] = []
    sink_id = loguru_logger.add(
        lambda message: records.append(message.record["message"]),
        level="WARNING",
    )
    try:
        yield records
    finally:
        loguru_logger.remove(sink_id)


def _config(cache: Path) -> dict:
    return {
        "risk_control": {
            "enabled": True,
            "sensitive_word_urls": [SOURCE_A, SOURCE_B],
            "cache_file": str(cache),
        }
    }


def _assert_incomplete(records: list[str]) -> None:
    assert any(INCOMPLETE in line for line in records), records


def test_full_success_then_source_failures_keep_published_snapshot(wordlist_dir, warnings):
    """Full success publishes; a later partial or total failure keeps that snapshot."""
    cache, sources = wordlist_dir
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    published = cache.read_bytes()
    assert published.startswith(SNAPSHOT_MARK.encode("utf-8") + b"\n")
    assert f"# source {SOURCE_A}\n".encode("utf-8") in published
    assert f"# source {SOURCE_B}\n".encode("utf-8") in published
    assert SYNTHETIC.encode("utf-8") + b"\n" in published
    assert risk_control.is_enabled() is True
    assert SYNTHETIC in risk_control._text_sanitizer.sensitive_words
    detected = risk_control.sanitize_text(f"leak {SYNTHETIC} now")
    assert detected["has_sensitive"] is True
    assert SYNTHETIC in detected["sensitive_words"]

    warnings.clear()
    sources.fail(SOURCE_A)
    sources.set_text(SOURCE_B, "secondword\npartialonly\n")
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    assert cache.read_bytes() == published
    assert b"partialonly" not in cache.read_bytes()
    assert risk_control.is_enabled() is True
    assert SYNTHETIC in risk_control._text_sanitizer.sensitive_words
    assert "partialonly" not in risk_control._text_sanitizer.sensitive_words
    assert risk_control.sanitize_text("partialonly")["has_sensitive"] is False
    kept = risk_control.sanitize_text(f"leak {SYNTHETIC} now")
    assert kept["has_sensitive"] is True
    _assert_incomplete(warnings)

    warnings.clear()
    sources.fail(SOURCE_B)
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    assert cache.read_bytes() == published
    assert SYNTHETIC in risk_control._text_sanitizer.sensitive_words
    assert risk_control.sanitize_text(f"leak {SYNTHETIC} now")["has_sensitive"] is True
    _assert_incomplete(warnings)


def test_mid_write_failure_does_not_leave_partial_cache(wordlist_dir, warnings):
    """A write that fails after open must not replace or truncate the cache file."""
    cache, sources = wordlist_dir
    manager = SensitiveWordsManager(_config(cache)["risk_control"])
    with patch("requests.get", side_effect=sources.get):
        first = manager.load_words()
    published = cache.read_bytes()
    names_before = sorted(path.name for path in cache.parent.iterdir())
    assert SYNTHETIC in first
    assert published

    sources.set_text(SOURCE_A, "brandnewword\nalsoword\n")
    sources.set_text(SOURCE_B, "brandnewword\nalsoword\n")
    attempts = {"writes": 0, "bytes_written": 0}
    real_open = open
    real_fdopen = os.fdopen

    def crashing_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if "w" in mode and os.path.abspath(str(file)) == os.path.abspath(cache):
            return _MidWriteFailure(handle, attempts)
        return handle

    def crashing_fdopen(fd, mode="r", *args, **kwargs):
        handle = real_fdopen(fd, mode, *args, **kwargs)
        if "w" in mode:
            return _MidWriteFailure(handle, attempts)
        return handle

    warnings.clear()
    with patch("requests.get", side_effect=sources.get), patch(
        "builtins.open", crashing_open
    ), patch("os.fdopen", crashing_fdopen):
        second = manager.load_words()

    sanitizer = TextSanitizer(second)
    assert attempts["writes"] >= 1
    assert attempts["bytes_written"] >= 1
    assert second == first
    assert SYNTHETIC in sanitizer.sensitive_words
    assert "brandnewword" not in sanitizer.sensitive_words
    assert cache.read_bytes() == published
    assert sorted(path.name for path in cache.parent.iterdir()) == names_before
    _assert_incomplete(warnings)


def test_first_start_partial_failure_does_not_report_enabled(wordlist_dir, warnings):
    """No prior snapshot plus one failed source must not look fully enabled."""
    cache, sources = wordlist_dir
    sources.fail(SOURCE_A)
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    text = f"leak {SYNTHETIC} and secondword"
    result = risk_control.sanitize_text(text)
    assert risk_control.is_enabled() is False
    assert not cache.exists()
    assert result["has_sensitive"] is False
    assert result["sanitized_text"] == text
    assert result["sensitive_words"] == []
    _assert_incomplete(warnings)


def test_first_start_total_failure_does_not_report_enabled(wordlist_dir, warnings):
    """Enabled config with zero loaded words must not report risk control as active."""
    cache, sources = wordlist_dir
    sources.fail(SOURCE_A)
    sources.fail(SOURCE_B)
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    assert risk_control.is_enabled() is False
    assert not cache.exists()
    assert risk_control._text_sanitizer is None
    _assert_incomplete(warnings)


def test_legitimate_empty_wordlist_replaces_snapshot_and_is_not_enabled(wordlist_dir, warnings):
    """Every source succeeding with no words publishes an empty snapshot.

    That empty snapshot replaces the previous one and does not report risk
    control as enabled. It is not an incomplete refresh.
    """
    cache, sources = wordlist_dir
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))
    assert SYNTHETIC.encode("utf-8") in cache.read_bytes()
    assert risk_control.is_enabled() is True

    warnings.clear()
    sources.set_text(SOURCE_A, "\n# comment only\n\n")
    sources.set_text(SOURCE_B, "")
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    text = f"see {SYNTHETIC}"
    result = risk_control.sanitize_text(text)
    assert cache.is_file()
    body = cache.read_text(encoding="utf-8")
    assert body.startswith(SNAPSHOT_MARK + "\n")
    assert f"# source {SOURCE_A}" in body
    assert f"# source {SOURCE_B}" in body
    assert [line for line in body.splitlines() if line and not line.startswith("#")] == []
    assert risk_control.is_enabled() is False
    assert result["has_sensitive"] is False
    assert result["sanitized_text"] == text
    assert not any(INCOMPLETE in line for line in warnings)
    assert any(EMPTY_SNAPSHOT in line for line in warnings), warnings


def test_parse_exception_keeps_previous_snapshot(wordlist_dir, warnings):
    """A source that cannot be parsed does not replace the published snapshot."""
    cache, sources = wordlist_dir
    manager = SensitiveWordsManager(_config(cache)["risk_control"])
    with patch("requests.get", side_effect=sources.get):
        first = manager.load_words()
    published = cache.read_bytes()
    warnings.clear()

    with patch("requests.get", side_effect=sources.get), patch.object(
        manager, "_parse_words", side_effect=ValueError("bad line")
    ):
        second = manager.load_words()

    assert second == first
    assert cache.read_bytes() == published
    joined = "\n".join(warnings)
    assert INCOMPLETE in joined
    assert "ValueError" in joined
    assert "bad line" in joined


def test_temp_cleanup_failure_reports_original_save_error(wordlist_dir, warnings):
    """Unlinking the temp file must not hide the original write failure."""
    cache, sources = wordlist_dir
    manager = SensitiveWordsManager(_config(cache)["risk_control"])
    with patch("requests.get", side_effect=sources.get):
        first = manager.load_words()
    published = cache.read_bytes()
    sources.set_text(SOURCE_A, "brandnewword\n")
    sources.set_text(SOURCE_B, "brandnewword\n")
    attempts = {"writes": 0, "bytes_written": 0}
    real_fdopen = os.fdopen

    def crashing_fdopen(fd, mode="r", *args, **kwargs):
        handle = real_fdopen(fd, mode, *args, **kwargs)
        if "w" in mode:
            return _MidWriteFailure(handle, attempts)
        return handle

    def broken_unlink(path):
        raise OSError("unlink denied")

    warnings.clear()
    with patch("requests.get", side_effect=sources.get), patch(
        "os.fdopen", crashing_fdopen
    ), patch("os.unlink", broken_unlink):
        second = manager.load_words()

    assert attempts["bytes_written"] >= 1
    assert second == first
    assert "brandnewword" not in second
    assert cache.read_bytes() == published
    joined = "\n".join(warnings)
    assert "mid-write failure" in joined
    assert "unlink denied" in joined
    assert INCOMPLETE in joined


def test_concurrent_refresh_keeps_one_snapshot(wordlist_dir):
    """Overlapping refreshes stay serialized so memory and disk are one version."""
    cache, _sources = wordlist_dir
    manager = SensitiveWordsManager(_config(cache)["risk_control"])
    holder = {"ident": None}
    overlap = threading.Event()
    first_fetch = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    state_lock = threading.Lock()

    def get(url, timeout=30, **_kwargs):
        ident = threading.get_ident()
        with state_lock:
            if holder["ident"] is None:
                holder["ident"] = ident
            is_holder = ident == holder["ident"]
            if not is_holder:
                overlap.set()
        if is_holder and url == SOURCE_A:
            first_fetch.set()
            assert release_first.wait(5)
        if is_holder:
            text = "alpha-holder\nsharedword\n" if url == SOURCE_A else "alpha-holder\n"
        else:
            text = "beta-other\nsharedword\n" if url == SOURCE_A else "beta-other\n"
        return _response(text)

    def run_second():
        second_started.set()
        manager.load_words()

    with patch("requests.get", side_effect=get):
        first = threading.Thread(target=manager.load_words)
        second = threading.Thread(target=run_second)
        first.start()
        assert first_fetch.wait(5)
        second.start()
        assert second_started.wait(5)
        overlapped = overlap.wait(2)
        release_first.set()
        first.join(5)
        second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert overlapped is False
    disk_words = {
        line.strip()
        for line in cache.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert manager.sensitive_words == disk_words
    assert manager.sensitive_words in (
        {"alpha-holder", "sharedword"},
        {"beta-other", "sharedword"},
    )


def test_legacy_cache_without_marker_is_not_complete(wordlist_dir, warnings):
    """A cache written by the old format is not reported as an active snapshot."""
    cache, sources = wordlist_dir
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(f"{SYNTHETIC}\nlegacyword\n", encoding="utf-8")
    sources.fail(SOURCE_A)
    sources.fail(SOURCE_B)
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    text = f"see {SYNTHETIC} legacyword"
    result = risk_control.sanitize_text(text)
    assert risk_control.is_enabled() is False
    assert risk_control._text_sanitizer is None
    assert result["has_sensitive"] is False
    assert result["sanitized_text"] == text
    assert any(UNMARKED in line for line in warnings)
    assert any(EMPTY_SNAPSHOT in line for line in warnings)


def test_marked_cache_reloads_words_only(wordlist_dir):
    """Integrity header and source lines are metadata, not sensitive words."""
    cache, _sources = wordlist_dir
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        f"{SNAPSHOT_MARK}\n# source {SOURCE_A}\n# source {SOURCE_B}\n{SYNTHETIC}\nsecondword\n",
        encoding="utf-8",
    )
    manager = SensitiveWordsManager(_config(cache)["risk_control"])
    with patch(
        "requests.get",
        side_effect=requests.exceptions.ConnectionError("down"),
    ):
        loaded = manager.load_words()

    assert loaded == {SYNTHETIC, "secondword"}


def test_failed_reinit_keeps_in_process_snapshot(wordlist_dir):
    """A failed re-init keeps the snapshot already active in this process."""
    cache, sources = wordlist_dir
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))
    assert SYNTHETIC in risk_control._text_sanitizer.sensitive_words
    cache.unlink()
    sources.fail(SOURCE_A)
    sources.fail(SOURCE_B)
    with patch("requests.get", side_effect=sources.get):
        risk_control.init_risk_control(_config(cache))

    assert risk_control.is_enabled() is True
    assert SYNTHETIC in risk_control._text_sanitizer.sensitive_words
    assert risk_control.sanitize_text(f"leak {SYNTHETIC}")["has_sensitive"] is True
