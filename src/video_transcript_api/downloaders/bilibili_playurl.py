"""Pure-Python Bilibili WBI playurl audio download with bounded Range reads.

This module replaces the archived external downloader binary. It asks the official
``x/player/wbi/playurl`` endpoint for anonymous audio streams without any
preview/demo flag, orders DASH/durl candidates without rewriting any CDN URL,
and downloads media through ``outbound_request_policy.managed_request`` using
fixed 4 MiB Range requests under the shared ``DownloadBudget`` and byte limits.

Logs and exceptions never include SESSDATA or full signed CDN URLs.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

from ..utils.logging import setup_logger
from ..utils.outbound_request_policy import (
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadReadError,
    DownloadSizeLimitExceeded,
    OutboundRequestRejected,
    check_written_bytes,
    managed_request,
)
from .bilibili_wbi import (
    USER_AGENT,
    bilibili_headers,
    fetch_json_with_deadline,
    fetch_wbi_keys,
    signed_wbi_params,
)

logger = setup_logger("bilibili_playurl")

PLAYURL_URL = "https://api.bilibili.com/x/player/wbi/playurl"
RANGE_CHUNK_SIZE = 4 * 1024 * 1024
_READ_CHUNK_SIZE = 256 * 1024
_EXCLUDED_AUDIO_IDS = {30250, 30251}
_CONTENT_RANGE_PATTERN = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_PCDN_HOST_MARKERS = ("mcdn", "szbdyd")


class BilibiliPlayurlError(RuntimeError):
    """A playurl fetch, media validation or candidate download failed."""


class AudioCandidatesExhausted(BilibiliPlayurlError):
    """Every candidate for the current playurl plan failed."""

    def __init__(self, message: str, *, refreshable: bool):
        super().__init__(message)
        self.refreshable = refreshable


@dataclass
class AudioPlan:
    """Ordered download plan derived from one playurl ``data`` payload."""

    kind: str
    tracks: list[list[str]] = field(default_factory=list)
    segments: list[list[str]] = field(default_factory=list)
    segment_durations: list[Optional[float]] = field(default_factory=list)


class _CandidateFailure(Exception):
    """A single candidate could not deliver valid media."""

    def __init__(self, reason: str, status: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status

    @property
    def refreshable(self) -> bool:
        return self.status in (403, 567)


def _host_only(url: str) -> str:
    try:
        return urlparse(url).hostname or "unknown"
    except ValueError:
        return "unknown"


def _log_failure(stage: str, reason: str, **fields) -> None:
    suffix = " ".join(f"{key}={value}" for key, value in fields.items())
    message = f"bilibili-playurl-failed stage={stage} reason={reason}"
    if suffix:
        message = f"{message} {suffix}"
    logger.warning(message)


def _valid_duration(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _is_pcdn_host(url: str) -> bool:
    hostname = (_host_only(url) or "").lower()
    return any(marker in hostname for marker in _PCDN_HOST_MARKERS)


def _ordered_dash_candidates(item: dict) -> list[str]:
    urls: list[str] = []
    base_url = item.get("baseUrl")
    if isinstance(base_url, str) and base_url:
        urls.append(base_url)
    backups = item.get("backupUrl")
    if isinstance(backups, list):
        for candidate in backups:
            if isinstance(candidate, str) and candidate and candidate not in urls:
                urls.append(candidate)
    # Stable sort keeps baseUrl ahead of backups inside the same CDN class.
    return sorted(urls, key=lambda url: 1 if _is_pcdn_host(url) else 0)


def _dash_tracks(data: dict) -> list[list[str]]:
    dash = data.get("dash")
    if not isinstance(dash, dict):
        return []
    audios = dash.get("audio")
    if not isinstance(audios, list):
        return []
    tracks: list[tuple[float, list[str]]] = []
    for item in audios:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        try:
            audio_id = int(raw_id)
        except (TypeError, ValueError):
            audio_id = None
        if audio_id in _EXCLUDED_AUDIO_IDS:
            continue
        codecs = str(item.get("codecs") or "").lower()
        if "mp4a" not in codecs:
            continue
        urls = _ordered_dash_candidates(item)
        if not urls:
            continue
        bandwidth = item.get("bandwidth")
        if isinstance(bandwidth, bool) or not isinstance(bandwidth, (int, float)):
            bandwidth = float("inf")
        tracks.append((float(bandwidth), urls))
    tracks.sort(key=lambda entry: entry[0])
    return [urls for _bandwidth, urls in tracks]


def _durl_segments(data: dict) -> tuple[list[list[str]], list[Optional[float]]]:
    durl = data.get("durl")
    if not isinstance(durl, list) or not durl:
        return [], []
    segments: list[list[str]] = []
    durations: list[Optional[float]] = []
    for item in durl:
        if not isinstance(item, dict):
            return [], []
        url = item.get("url")
        candidates: list[str] = []
        if isinstance(url, str) and url:
            candidates.append(url)
        backups = item.get("backup_url", item.get("backupUrl"))
        if isinstance(backups, list):
            for candidate in backups:
                if isinstance(candidate, str) and candidate and candidate not in candidates:
                    candidates.append(candidate)
        if not candidates:
            return [], []
        segments.append(candidates)
        length_ms = item.get("length")
        duration = None
        if isinstance(length_ms, (int, float)) and not isinstance(length_ms, bool):
            duration = _valid_duration(float(length_ms) / 1000.0)
        durations.append(duration)
    return segments, durations


def build_audio_plan(data: dict) -> AudioPlan:
    """Build an ordered audio plan from a playurl ``data`` object."""
    if not isinstance(data, dict):
        _log_failure("playurl", "missing_data")
        raise BilibiliPlayurlError("bilibili-playurl-failed: stage=playurl reason=missing_data")
    tracks = _dash_tracks(data)
    if tracks:
        return AudioPlan(kind="dash", tracks=tracks)
    segments, durations = _durl_segments(data)
    if segments:
        return AudioPlan(
            kind="durl", segments=segments, segment_durations=durations
        )
    _log_failure("playurl", "no_audio_stream")
    raise BilibiliPlayurlError(
        "bilibili-playurl-failed: stage=playurl reason=no_audio_stream"
    )


def fetch_playurl(
    *,
    bvid: str,
    cid: int,
    buvid3: str,
    budget: DownloadBudget,
    aid: Optional[int] = None,
) -> dict:
    """Fetch the anonymous WBI playurl payload under the shared deadline."""
    headers = bilibili_headers(bvid, None, buvid3)
    img_key, sub_key = fetch_wbi_keys(headers, budget=budget)
    params = {
        "bvid": bvid,
        "cid": cid,
        "fnval": 16,
        "fnver": 0,
        "fourk": 0,
    }
    if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0:
        params["aid"] = aid
    signed = signed_wbi_params(
        params, img_key, sub_key, wts=int(time.time())
    )
    status, payload = fetch_json_with_deadline(
        PLAYURL_URL,
        headers=headers,
        params=signed,
        budget=budget,
        source="bilibili-playurl",
    )
    if status < 200 or status >= 300:
        _log_failure("playurl", f"http_{status}", bvid=bvid)
        raise BilibiliPlayurlError(
            f"bilibili-playurl-failed: stage=playurl reason=http_{status}"
        )
    if not isinstance(payload, dict):
        _log_failure("playurl", "invalid_json", bvid=bvid)
        raise BilibiliPlayurlError(
            "bilibili-playurl-failed: stage=playurl reason=invalid_json"
        )
    code = payload.get("code")
    if code != 0:
        _log_failure("playurl", "api_error", bvid=bvid, code=code)
        raise BilibiliPlayurlError(
            f"bilibili-playurl-failed: stage=playurl reason=api_error code={code}"
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        _log_failure("playurl", "missing_data", bvid=bvid)
        raise BilibiliPlayurlError(
            "bilibili-playurl-failed: stage=playurl reason=missing_data"
        )
    if data.get("is_preview") in (1, True, "1"):
        _log_failure("playurl", "preview_only", bvid=bvid)
        raise BilibiliPlayurlError(
            "bilibili-playurl-failed: stage=playurl reason=preview_only"
        )
    return data


def _parse_content_range(value: Optional[str]) -> Optional[tuple[int, int, int]]:
    if not isinstance(value, str):
        return None
    match = _CONTENT_RANGE_PATTERN.match(value.strip())
    if match is None:
        return None
    start, end, total = (int(group) for group in match.groups())
    return start, end, total


def _read_response_body(
    response,
    handle,
    *,
    declared_length: Optional[int],
    budget: DownloadBudget,
    max_bytes: int,
    source: str,
    bytes_used: int,
    written_before: int,
) -> int:
    received = 0
    try:
        for chunk in response.iter_content(chunk_size=_READ_CHUNK_SIZE):
            budget.ensure(source)
            if not chunk:
                continue
            if declared_length is not None and received + len(chunk) > declared_length:
                raise _CandidateFailure("protocol_length_mismatch")
            check_written_bytes(
                source,
                bytes_used + written_before + received + len(chunk),
                max_bytes,
            )
            handle.write(chunk)
            received += len(chunk)
    except _CandidateFailure:
        raise
    except DownloadSizeLimitExceeded:
        raise
    except DownloadDeadlineExceeded:
        raise
    except (requests.exceptions.RequestException, DownloadReadError) as exc:
        if budget.expired():
            budget.ensure(source)
        raise _CandidateFailure("network_error") from exc
    return received


def _download_url_to_path(
    url: str,
    path: str,
    *,
    bvid: str,
    budget: DownloadBudget,
    max_bytes: int,
    bytes_used: int,
) -> int:
    """Download one URL into ``path`` via bounded Range chunks."""
    base_headers = {
        "User-Agent": USER_AGENT,
        "Referer": f"https://www.bilibili.com/video/{bvid}",
    }
    offset = 0
    expected_total: Optional[int] = None
    try:
        with open(path, "wb") as handle:
            while True:
                budget.ensure("bilibili-cdn")
                headers = dict(base_headers)
                headers["Range"] = f"bytes={offset}-{offset + RANGE_CHUNK_SIZE - 1}"
                try:
                    response = managed_request(
                        "GET",
                        url,
                        headers=headers,
                        stream=True,
                        timeout=budget.request_timeout("bilibili-cdn"),
                    )
                except OutboundRequestRejected:
                    raise
                except (requests.exceptions.RequestException, DownloadReadError) as exc:
                    if budget.expired():
                        budget.ensure("bilibili-cdn")
                    raise _CandidateFailure("network_error") from exc
                try:
                    status = response.status_code
                    if status in (403, 567):
                        raise _CandidateFailure(f"http_{status}", status=status)
                    if status == 206:
                        parsed = _parse_content_range(
                            response.headers.get("Content-Range")
                        )
                        if parsed is None:
                            raise _CandidateFailure("protocol_invalid_content_range")
                        start, end, total = parsed
                        if total <= 0 or start != offset:
                            raise _CandidateFailure("protocol_range_offset_mismatch")
                        if expected_total is None:
                            expected_total = total
                        elif total != expected_total:
                            raise _CandidateFailure("protocol_range_total_mismatch")
                        expected_end = min(
                            offset + RANGE_CHUNK_SIZE - 1, expected_total - 1
                        )
                        if end != expected_end:
                            raise _CandidateFailure("protocol_range_length_mismatch")
                        declared_length = end - start + 1
                        content_length = response.headers.get("Content-Length")
                        if content_length is not None:
                            try:
                                declared_header = int(content_length)
                            except (TypeError, ValueError):
                                raise _CandidateFailure("protocol_invalid_content_length")
                            if declared_header != declared_length:
                                raise _CandidateFailure(
                                    "protocol_content_length_mismatch"
                                )
                        check_written_bytes(
                            "bilibili-cdn",
                            bytes_used + offset + declared_length,
                            max_bytes,
                        )
                        received = _read_response_body(
                            response,
                            handle,
                            declared_length=declared_length,
                            budget=budget,
                            max_bytes=max_bytes,
                            source="bilibili-cdn",
                            bytes_used=bytes_used,
                            written_before=offset,
                        )
                        if received != declared_length:
                            raise _CandidateFailure("protocol_range_body_mismatch")
                        offset += declared_length
                        if offset > expected_total:
                            raise _CandidateFailure("protocol_range_overflow")
                        if offset == expected_total:
                            return offset
                        continue
                    if status == 200 and offset == 0:
                        content_length = response.headers.get("Content-Length")
                        declared_length = None
                        if content_length is not None:
                            try:
                                declared_length = int(content_length)
                            except (TypeError, ValueError):
                                raise _CandidateFailure("protocol_invalid_content_length")
                            if declared_length <= 0:
                                raise _CandidateFailure("protocol_empty_body")
                            check_written_bytes(
                                "bilibili-cdn",
                                bytes_used + declared_length,
                                max_bytes,
                            )
                        received = _read_response_body(
                            response,
                            handle,
                            declared_length=declared_length,
                            budget=budget,
                            max_bytes=max_bytes,
                            source="bilibili-cdn",
                            bytes_used=bytes_used,
                            written_before=0,
                        )
                        if declared_length is not None and received != declared_length:
                            raise _CandidateFailure("protocol_body_length_mismatch")
                        if received <= 0:
                            raise _CandidateFailure("protocol_empty_body")
                        return received
                    raise _CandidateFailure(
                        f"http_{status}", status=status
                    )
                finally:
                    response.close()
    except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
        raise
    except _CandidateFailure:
        _unlink(path)
        raise
    except OSError as exc:
        _unlink(path)
        raise _CandidateFailure("storage_error") from exc


def _unlink(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("bilibili-playurl-failed stage=cleanup reason=unlink_failed")


def _new_temp_path(target_path: str, suffix: str = ".part") -> str:
    directory = os.path.dirname(os.path.abspath(target_path))
    fd, temp_path = tempfile.mkstemp(
        dir=directory, prefix=".bilibili-", suffix=suffix
    )
    os.close(fd)
    return temp_path


def _escape_concat_path(path: str) -> str:
    absolute = os.path.abspath(path)
    return absolute.replace("'", "'\\''")


def _concat_audio_segments(
    segment_paths: list[str],
    output_path: str,
    *,
    budget: DownloadBudget,
    runner: Optional[Callable] = None,
) -> None:
    list_path = f"{output_path}.concat.txt"
    with open(list_path, "w", encoding="utf-8") as handle:
        for segment_path in segment_paths:
            handle.write(f"file '{_escape_concat_path(segment_path)}'\n")
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        list_path,
        "-map",
        "0:a:0",
        "-vn",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        output_path,
    ]
    run = runner or subprocess.run
    try:
        budget.ensure("bilibili-concat")
        try:
            result = run(
                command, capture_output=True, timeout=max(0.001, budget.remaining())
            )
        except subprocess.TimeoutExpired as exc:
            if budget.expired():
                budget.ensure("bilibili-concat")
            _log_failure("concat", "ffmpeg_timeout")
            raise BilibiliPlayurlError(
                "bilibili-playurl-failed: stage=concat reason=ffmpeg_timeout"
            ) from exc
        if result.returncode != 0:
            _log_failure("concat", "ffmpeg_failed")
            raise BilibiliPlayurlError(
                "bilibili-playurl-failed: stage=concat reason=ffmpeg_failed"
            )
    finally:
        _unlink(list_path)


def _candidate_failure_from_exception(exc: Exception) -> _CandidateFailure:
    if isinstance(exc, _CandidateFailure):
        return exc
    if isinstance(exc, OutboundRequestRejected):
        return _CandidateFailure("outbound_rejected")
    if isinstance(exc, requests.exceptions.RequestException):
        return _CandidateFailure("network_error")
    if isinstance(exc, DownloadReadError):
        return _CandidateFailure("network_error")
    raise exc


def _attempt_dash_plan(
    plan: AudioPlan,
    *,
    bvid: str,
    budget: DownloadBudget,
    max_bytes: int,
    target_path: str,
    validator: Callable[[str, Optional[float]], bool],
    expected_duration: Optional[float],
    failures: list[_CandidateFailure],
) -> bool:
    for track_index, candidates in enumerate(plan.tracks):
        for candidate_index, url in enumerate(candidates):
            temp_path = _new_temp_path(target_path)
            host = _host_only(url)
            try:
                _download_url_to_path(
                    url,
                    temp_path,
                    bvid=bvid,
                    budget=budget,
                    max_bytes=max_bytes,
                    bytes_used=0,
                )
            except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
                _unlink(temp_path)
                raise
            except Exception as exc:
                failure = _candidate_failure_from_exception(exc)
                _unlink(temp_path)
                failures.append(failure)
                _log_failure(
                    "candidate",
                    failure.reason,
                    track=track_index,
                    candidate=candidate_index,
                    host=host,
                )
                continue
            if validator(temp_path, expected_duration):
                os.replace(temp_path, target_path)
                logger.info(
                    "bilibili-playurl-selected stage=dash "
                    f"bvid={bvid} track={track_index} host={host} "
                    f"expected_duration={expected_duration}"
                )
                return True
            _unlink(temp_path)
            failures.append(_CandidateFailure("validation_failed"))
            _log_failure(
                "candidate",
                "validation_failed",
                track=track_index,
                candidate=candidate_index,
                host=host,
            )
    return False


def _attempt_durl_plan(
    plan: AudioPlan,
    *,
    bvid: str,
    budget: DownloadBudget,
    max_bytes: int,
    target_path: str,
    validator: Callable[[str, Optional[float]], bool],
    expected_duration: Optional[float],
    failures: list[_CandidateFailure],
    ffmpeg_runner: Optional[Callable],
) -> bool:
    segment_paths: list[str] = []
    bytes_used = 0
    concat_output: Optional[str] = None
    try:
        for segment_index, candidates in enumerate(plan.segments):
            segment_duration = (
                plan.segment_durations[segment_index]
                if segment_index < len(plan.segment_durations)
                else None
            )
            delivered = False
            for candidate_index, url in enumerate(candidates):
                temp_path = _new_temp_path(target_path)
                host = _host_only(url)
                try:
                    written = _download_url_to_path(
                        url,
                        temp_path,
                        bvid=bvid,
                        budget=budget,
                        max_bytes=max_bytes,
                        bytes_used=bytes_used,
                    )
                except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
                    _unlink(temp_path)
                    raise
                except Exception as exc:
                    failure = _candidate_failure_from_exception(exc)
                    _unlink(temp_path)
                    failures.append(failure)
                    _log_failure(
                        "candidate",
                        failure.reason,
                        segment=segment_index,
                        candidate=candidate_index,
                        host=host,
                    )
                    continue
                if validator(temp_path, segment_duration):
                    segment_paths.append(temp_path)
                    bytes_used += written
                    delivered = True
                    break
                _unlink(temp_path)
                failures.append(_CandidateFailure("validation_failed"))
                _log_failure(
                    "candidate",
                    "validation_failed",
                    segment=segment_index,
                    candidate=candidate_index,
                    host=host,
                )
            if not delivered:
                _log_failure(
                    "durl", "segment_candidates_exhausted", bvid=bvid, segment=segment_index
                )
                return False
        concat_output = _new_temp_path(target_path, suffix=".m4a")
        _concat_audio_segments(
            segment_paths,
            concat_output,
            budget=budget,
            runner=ffmpeg_runner,
        )
        if validator(concat_output, expected_duration):
            os.replace(concat_output, target_path)
            concat_output = None
            logger.info(
                f"bilibili-playurl-selected stage=durl bvid={bvid} "
                f"segments={len(segment_paths)} expected_duration={expected_duration}"
            )
            return True
        _log_failure("durl", "concat_validation_failed", bvid=bvid)
        return False
    finally:
        for segment_path in segment_paths:
            _unlink(segment_path)
        _unlink(concat_output)


def download_audio(
    plan: AudioPlan,
    *,
    bvid: str,
    budget: DownloadBudget,
    max_bytes: int,
    target_path: str,
    validator: Callable[[str, Optional[float]], bool],
    expected_duration: Optional[float] = None,
    ffmpeg_runner: Optional[Callable] = None,
) -> None:
    """Download and publish the first candidate that passes ``validator``.

    The validator is the only media/duration acceptance point and runs inside
    the candidate loop before ``os.replace`` publishes the file.
    """
    failures: list[_CandidateFailure] = []
    if plan.kind == "dash":
        if _attempt_dash_plan(
            plan,
            bvid=bvid,
            budget=budget,
            max_bytes=max_bytes,
            target_path=target_path,
            validator=validator,
            expected_duration=expected_duration,
            failures=failures,
        ):
            return
    elif plan.kind == "durl":
        if _attempt_durl_plan(
            plan,
            bvid=bvid,
            budget=budget,
            max_bytes=max_bytes,
            target_path=target_path,
            validator=validator,
            expected_duration=expected_duration,
            failures=failures,
            ffmpeg_runner=ffmpeg_runner,
        ):
            return
    else:
        _log_failure("download", "unknown_plan_kind", bvid=bvid, kind=plan.kind)
        raise BilibiliPlayurlError(
            "bilibili-playurl-failed: stage=download reason=unknown_plan_kind"
        )

    refreshable = bool(failures) and all(
        failure.refreshable for failure in failures
    )
    _log_failure(
        "download",
        "candidates_exhausted",
        bvid=bvid,
        refreshable=refreshable,
    )
    raise AudioCandidatesExhausted(
        "bilibili-playurl-failed: stage=download reason=candidates_exhausted",
        refreshable=refreshable,
    )
