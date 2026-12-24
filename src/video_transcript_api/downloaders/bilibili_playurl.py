"""Pure-Python Bilibili WBI ``playurl`` audio fetch and bounded Range download.

The audio stream is resolved through the official signed
``x/player/wbi/playurl`` endpoint (``fnval=16``, no ``try_look``, so the
API is never asked for a preview stream) and then
downloaded with explicit ``Range: bytes=start-end`` requests through the
managed outbound policy.  Signed CDN URLs are used verbatim; only their
attempt order changes (official CDN before PCDN).  CDN requests never carry
``SESSDATA``.
"""

from __future__ import annotations

import json
import math
import os
import re
import requests
import subprocess
import tempfile
import time
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

from ..utils.logging import setup_logger
from ..utils.outbound_request_policy import (
    DOWNLOAD_CHUNK_SIZE,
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
    fetch_wbi_keys,
    read_json_within_budget,
    signed_wbi_params,
)

logger = setup_logger("bilibili_playurl")

PLAYURL_URL = "https://api.bilibili.com/x/player/wbi/playurl"
# 受管有界分块大小：B 站部分 CDN 对无 Range 或超大 Range 响应 403/567。
RANGE_CHUNK_BYTES = 4 * 1024 * 1024
_PLAYURL_FIXED_PARAMS = {"fnval": 16, "fnver": 0, "fourk": 0}
# 时长判据容差：元数据是整数秒，只容忍 max(2s, 2%) 的偏短。
_MIN_DURATION_TOLERANCE_SEC = 2.0
_DURATION_TOLERANCE_RATIO = 0.02
_PROBE_TIMEOUT_SEC = 30.0
_EXTRACT_TIMEOUT_SEC = 600.0
_LOSSLESS_AUDIO_IDS = frozenset({30250, 30251})
_PCDN_HOST_MARKERS = ("mcdn", "szbdyd")
_AUTH_FAILURE_STATUSES = frozenset({403, 567})
_CONTENT_RANGE_PATTERN = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")


class BilibiliPlayurlError(RuntimeError):
    """No audio stream could be delivered for this video page."""


def _finite_number(value) -> Optional[float]:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
    ):
        return None
    return float(value)


def is_duration_mismatch(
    actual_duration_sec: Optional[float], baseline_duration_sec: Optional[float]
) -> bool:
    """True when the audio is too short for ``baseline`` (a preview/truncation).

    Without a valid positive baseline nothing can be judged (False).  With a
    baseline, an unknown or non-positive actual duration fails closed.
    """
    baseline = _finite_number(baseline_duration_sec)
    if baseline is None or baseline <= 0:
        return False
    actual = _finite_number(actual_duration_sec)
    if actual is None or actual <= 0:
        return True
    return (
        actual
        < baseline
        - max(_MIN_DURATION_TOLERANCE_SEC, baseline * _DURATION_TOLERANCE_RATIO)
    )


def probe_audio_duration(path: str) -> Optional[float]:
    """Return the audio duration (seconds) of ``path`` via ffprobe.

    ``None`` means the file is not valid media, has no audio stream, or its
    duration cannot be determined.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", path,
            ],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list) or not any(
        isinstance(stream, dict) and stream.get("codec_type") == "audio"
        for stream in streams
    ):
        return None
    format_info = data.get("format")
    raw_durations = [
        format_info.get("duration") if isinstance(format_info, dict) else None,
        *(
            stream.get("duration")
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ),
    ]
    for raw in raw_durations:
        try:
            duration = _finite_number(float(raw))
        except (TypeError, ValueError):
            continue
        if duration is not None and duration > 0:
            return duration
    return None


class _CandidateRejected(Exception):
    """One candidate URL failed; the next candidate may still succeed."""

    def __init__(self, reason: str, *, status: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status

    @property
    def auth_expired(self) -> bool:
        return self.status in _AUTH_FAILURE_STATUSES


def fetch_playurl(
    bvid: str,
    aid: int,
    cid: int,
    *,
    sessdata: Optional[str] = None,
    buvid3: Optional[str] = None,
    budget: DownloadBudget,
) -> dict:
    """Call the signed WBI playurl endpoint and return its ``data`` object.

    The WBI key fetch and the playurl request both run under ``budget``.
    """
    img_key, sub_key = fetch_wbi_keys(
        bvid, sessdata=sessdata, buvid3=buvid3, budget=budget
    )
    params = signed_wbi_params(
        {"aid": aid, "bvid": bvid, "cid": cid, **_PLAYURL_FIXED_PARAMS},
        img_key,
        sub_key,
        wts=int(time.time()),
    )
    payload = read_json_within_budget(
        PLAYURL_URL,
        headers=bilibili_headers(bvid, sessdata=sessdata, buvid3=buvid3),
        budget=budget,
        params=params,
    )
    code = payload.get("code") if isinstance(payload, dict) else None
    if code != 0:
        logger.warning(
            f"bilibili-playurl-failed stage=playurl bvid={bvid} code={code}"
        )
        raise BilibiliPlayurlError(f"bilibili-playurl-failed: playurl code={code}")
    data = payload.get("data")
    if not isinstance(data, dict):
        logger.warning(
            f"bilibili-playurl-failed stage=playurl bvid={bvid} reason=missing_data"
        )
        raise BilibiliPlayurlError("bilibili-playurl-failed: playurl returned no data")
    if data.get("is_preview") in (1, True, "1"):
        logger.warning(
            f"bilibili-playurl-failed stage=playurl bvid={bvid} reason=preview_only"
        )
        raise BilibiliPlayurlError("bilibili-playurl-failed: preview_only")
    return data


def _is_ordinary_aac(track: dict) -> bool:
    if track.get("id") in _LOSSLESS_AUDIO_IDS:
        return False
    codecs = str(track.get("codecs") or "").lower()
    if codecs and not codecs.startswith("mp4a"):
        return False
    return True


def _track_urls(track: dict) -> list[str]:
    urls: list[str] = []
    base = track.get("baseUrl") or track.get("base_url")
    if isinstance(base, str) and base:
        urls.append(base)
    for key in ("backupUrl", "backup_url"):
        backups = track.get(key)
        if not isinstance(backups, list):
            continue
        for backup in backups:
            if isinstance(backup, str) and backup and backup not in urls:
                urls.append(backup)
    return urls


def _is_pcdn_url(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").lower()
    return any(marker in hostname for marker in _PCDN_HOST_MARKERS)


def ordered_candidate_urls(track: dict) -> list[str]:
    """Official CDN candidates first, PCDN last; URLs are never rewritten."""
    urls = list(track.get("urls") or [])
    return [url for url in urls if not _is_pcdn_url(url)] + [
        url for url in urls if _is_pcdn_url(url)
    ]


def _durl_track(entries: list) -> Optional[dict]:
    """Describe a durl stream: ordered segments, each with its own candidates."""
    segments: list[list[str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        urls: list[str] = []
        url = entry.get("url")
        if isinstance(url, str) and url:
            urls.append(url)
        for key in ("backup_url", "backupUrl"):
            backups = entry.get(key)
            if not isinstance(backups, list):
                continue
            for backup in backups:
                if isinstance(backup, str) and backup and backup not in urls:
                    urls.append(backup)
        if not urls:
            return None
        segments.append(urls)
    return {"id": None, "bandwidth": 0, "segments": segments}


def select_audio_tracks(data: dict) -> list[dict]:
    """Pick ordinary AAC tracks by ascending bandwidth, falling back to durl.

    DASH tracks carry ``urls`` (alternatives of one stream); a durl track
    carries ``segments`` (ordered parts, each with its own alternatives).
    """
    dash = data.get("dash")
    audio = dash.get("audio") if isinstance(dash, dict) else None
    tracks: list[dict] = []
    if isinstance(audio, list):
        for track in audio:
            if not isinstance(track, dict) or not _is_ordinary_aac(track):
                continue
            urls = _track_urls(track)
            if not urls:
                continue
            bandwidth = track.get("bandwidth")
            if (
                not isinstance(bandwidth, (int, float))
                or isinstance(bandwidth, bool)
                or not math.isfinite(bandwidth)
            ):
                bandwidth = float("inf")
            tracks.append({
                "id": track.get("id"),
                "bandwidth": bandwidth,
                "urls": urls,
            })
        tracks.sort(key=lambda item: (item["bandwidth"], str(item["id"])))
    if tracks:
        return tracks
    durl = data.get("durl")
    if isinstance(durl, list) and durl:
        fallback = _durl_track(durl)
        if fallback is not None:
            return [fallback]
    return []


def _url_host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _parse_content_range(value: Optional[str]) -> tuple[int, int, int]:
    match = _CONTENT_RANGE_PATTERN.match((value or "").strip())
    if match is None:
        raise _CandidateRejected("bad_content_range")
    start, stop, total = (int(group) for group in match.groups())
    if stop < start or total <= stop:
        raise _CandidateRejected("bad_content_range")
    return start, stop, total


def _stream_body(
    response,
    handle,
    *,
    budget: DownloadBudget,
    max_bytes: int,
    written_so_far: int,
) -> int:
    received = 0
    try:
        for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_SIZE):
            budget.ensure("bilibili")
            if not chunk:
                continue
            received += len(chunk)
            check_written_bytes("bilibili", written_so_far + received, max_bytes)
            handle.write(chunk)
    except requests.RequestException as exc:
        raise _CandidateRejected(
            f"read_error:{type(exc).__name__}"
        ) from exc
    return received


def _download_candidate(
    url: str,
    *,
    bvid: str,
    directory: str,
    budget: DownloadBudget,
    max_bytes: int,
) -> tuple[str, int, int, str]:
    """Download one candidate URL into a sibling temp file via Range chunks."""
    host = _url_host(url)
    fd, temp_path = tempfile.mkstemp(
        dir=directory, prefix=".bilibili-", suffix=".m4a"
    )
    written = 0
    expected_total = None
    chunks = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            while expected_total is None or written < expected_total:
                end = written + RANGE_CHUNK_BYTES - 1
                if expected_total is not None:
                    end = min(end, expected_total - 1)
                headers = {
                    "User-Agent": USER_AGENT,
                    "Referer": f"https://www.bilibili.com/video/{bvid}",
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    "Range": f"bytes={written}-{end}",
                }
                response = managed_request(
                    "GET",
                    url,
                    headers=headers,
                    stream=True,
                    timeout=budget.request_timeout("bilibili"),
                )
                try:
                    status = response.status_code
                    if status == 206:
                        start, stop, total = _parse_content_range(
                            response.headers.get("Content-Range")
                        )
                        if start != written:
                            raise _CandidateRejected("range_gap")
                        if expected_total is None:
                            check_written_bytes("bilibili", total, max_bytes)
                            expected_total = total
                        elif total != expected_total:
                            raise _CandidateRejected("total_length_changed")
                        declared = stop - start + 1
                        received = _stream_body(
                            response,
                            handle,
                            budget=budget,
                            max_bytes=max_bytes,
                            written_so_far=written,
                        )
                        if received != declared:
                            raise _CandidateRejected("chunk_length_mismatch")
                        written += received
                        chunks += 1
                    elif status == 200:
                        if written != 0:
                            raise _CandidateRejected("unexpected_full_body")
                        declared_header = response.headers.get("Content-Length")
                        declared = None
                        if declared_header is not None:
                            try:
                                declared = int(declared_header)
                            except ValueError:
                                raise _CandidateRejected(
                                    "bad_content_length"
                                ) from None
                            check_written_bytes("bilibili", declared, max_bytes)
                        received = _stream_body(
                            response,
                            handle,
                            budget=budget,
                            max_bytes=max_bytes,
                            written_so_far=0,
                        )
                        if declared is not None and received != declared:
                            raise _CandidateRejected("length_mismatch")
                        written = received
                        expected_total = written
                        chunks += 1
                    else:
                        raise _CandidateRejected(
                            f"status_{status}", status=status
                        )
                finally:
                    response.close()
        if expected_total is not None and written != expected_total:
            raise _CandidateRejected("incomplete_body")
        if written == 0:
            raise _CandidateRejected("empty_body")
        return temp_path, written, chunks, host
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def _ensure_valid_candidate(
    temp_path: str,
    *,
    validate_candidate: Optional[Callable[[str], Optional[float]]],
    baseline_duration_sec: Optional[float],
) -> None:
    """Probe a finished candidate; on failure delete it and reject."""
    reason = None
    if validate_candidate is not None:
        duration = validate_candidate(temp_path)
        if duration is None:
            reason = "invalid_media"
        elif is_duration_mismatch(duration, baseline_duration_sec):
            reason = "duration_mismatch"
    if reason is not None:
        os.unlink(temp_path)
        raise _CandidateRejected(reason)


def _extract_durl_audio(temp_paths: list[str], directory: str) -> str:
    """Concatenate downloaded durl segments and extract pure AAC audio."""
    list_fd, list_path = tempfile.mkstemp(
        dir=directory, prefix=".bilibili-", suffix=".txt"
    )
    out_fd, out_path = tempfile.mkstemp(
        dir=directory, prefix=".bilibili-", suffix=".m4a"
    )
    os.close(out_fd)
    try:
        with os.fdopen(list_fd, "w", encoding="utf-8") as handle:
            for path in temp_paths:
                handle.write(f"file '{os.path.abspath(path)}'\n")
        result = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", list_path,
                "-vn", "-c:a", "aac", out_path,
            ],
            capture_output=True,
            timeout=_EXTRACT_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        os.unlink(out_path)
        raise _CandidateRejected("durl_extract_failed") from exc
    finally:
        os.unlink(list_path)
    if result.returncode != 0:
        os.unlink(out_path)
        raise _CandidateRejected("durl_extract_failed")
    return out_path


def _download_durl_track(
    track: dict,
    *,
    bvid: str,
    directory: str,
    budget: DownloadBudget,
    max_bytes: int,
) -> tuple[str, int, int, str]:
    """Download every durl segment in order, then extract the joined audio."""
    temp_paths: list[str] = []
    written = 0
    chunks = 0
    hosts: list[str] = []
    try:
        for index, candidates in enumerate(track["segments"]):
            remaining_bytes = max_bytes - written if max_bytes else 0
            last_exc: Optional[_CandidateRejected] = None
            for url in candidates:
                try:
                    temp_path, received, chunk_count, host = _download_candidate(
                        url,
                        bvid=bvid,
                        directory=directory,
                        budget=budget,
                        max_bytes=remaining_bytes,
                    )
                except _CandidateRejected as exc:
                    last_exc = exc
                    logger.warning(
                        "bilibili-playurl-failed "
                        f"stage=durl_segment segment={index + 1} bvid={bvid} "
                        f"host={_url_host(url)} status={exc.status} "
                        f"reason={exc.reason}"
                    )
                    continue
                temp_paths.append(temp_path)
                written += received
                chunks += chunk_count
                hosts.append(host)
                last_exc = None
                break
            if last_exc is not None:
                raise _CandidateRejected(
                    f"durl_segment_failed:{index + 1}:{last_exc.reason}",
                    status=last_exc.status,
                )
        out_path = _extract_durl_audio(temp_paths, directory)
        return out_path, written, chunks, ",".join(hosts)
    finally:
        for path in temp_paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


def download_audio(
    *,
    bvid: str,
    aid: int,
    cid: int,
    sessdata: Optional[str] = None,
    buvid3: Optional[str] = None,
    dest_path: str,
    max_bytes: int = 0,
    budget: Optional[DownloadBudget] = None,
    expected_duration_sec: Optional[float] = None,
    validate_candidate: Optional[Callable[[str], Optional[float]]] = None,
) -> int:
    """Resolve and download one complete audio stream to ``dest_path``.

    ``validate_candidate(temp_path)`` returns the audio duration of a
    finished candidate (``None`` = invalid); a candidate is published only
    when it is valid and not shorter than the baseline duration.
    """
    budget = budget or DownloadBudget()
    directory = os.path.dirname(os.path.abspath(dest_path))
    last_stage = "not_started"
    for refresh_attempt in range(2):
        budget.ensure("bilibili")
        try:
            data = fetch_playurl(
                bvid,
                aid,
                cid,
                sessdata=sessdata,
                buvid3=buvid3,
                budget=budget,
            )
        except BilibiliPlayurlError:
            raise
        except requests.exceptions.Timeout as exc:
            if budget.expired():
                budget.ensure("bilibili")
            logger.warning(
                f"bilibili-playurl-failed stage=playurl bvid={bvid} "
                f"error={type(exc).__name__}"
            )
            raise BilibiliPlayurlError(
                f"bilibili-playurl-failed: stage=playurl error={type(exc).__name__}"
            ) from exc
        except (requests.RequestException, ValueError) as exc:
            logger.warning(
                f"bilibili-playurl-failed stage=playurl bvid={bvid} "
                f"error={type(exc).__name__}"
            )
            raise BilibiliPlayurlError(
                f"bilibili-playurl-failed: stage=playurl error={type(exc).__name__}"
            ) from exc
        baseline_duration_sec = _finite_number(expected_duration_sec)
        if baseline_duration_sec is None:
            baseline_duration_sec = _finite_number(data.get("timelength"))
            if baseline_duration_sec is not None:
                baseline_duration_sec /= 1000
        declared_duration_sec = _finite_number(data.get("timelength"))
        if declared_duration_sec is not None:
            declared_duration_sec /= 1000
        # timelength 缺失时无法预判，交给落盘后的实际时长校验。
        if (
            declared_duration_sec is not None
            and is_duration_mismatch(declared_duration_sec, baseline_duration_sec)
        ):
            logger.warning(
                "bilibili-playurl-failed stage=playurl "
                f"bvid={bvid} reason=preview_only "
                f"declared_duration_sec={declared_duration_sec} "
                f"baseline_duration_sec={baseline_duration_sec}"
            )
            raise BilibiliPlayurlError(
                "bilibili-playurl-failed: reason=preview_only"
            )
        tracks = select_audio_tracks(data)
        if not tracks:
            logger.warning(
                f"bilibili-playurl-failed stage=track_selection bvid={bvid}"
            )
            raise BilibiliPlayurlError(
                "bilibili-playurl-failed: selected page has no audio tracks"
            )
        all_auth_failures = True
        for track in tracks:
            # DASH: every URL is an alternative of the same stream.
            # durl: one pseudo-candidate joining all ordered segments.
            candidates = (
                ordered_candidate_urls(track) if track.get("urls") else [None]
            )
            for url in candidates:
                host = _url_host(url) if url else "durl"
                try:
                    if url is None:
                        temp_path, written, chunks, host = _download_durl_track(
                            track,
                            bvid=bvid,
                            directory=directory,
                            budget=budget,
                            max_bytes=max_bytes,
                        )
                    else:
                        temp_path, written, chunks, host = _download_candidate(
                            url,
                            bvid=bvid,
                            directory=directory,
                            budget=budget,
                            max_bytes=max_bytes,
                        )
                    _ensure_valid_candidate(
                        temp_path,
                        validate_candidate=validate_candidate,
                        baseline_duration_sec=baseline_duration_sec,
                    )
                except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
                    raise
                except _CandidateRejected as exc:
                    last_stage = exc.reason
                    if not exc.auth_expired:
                        all_auth_failures = False
                    logger.warning(
                        "bilibili-playurl-failed "
                        f"stage=candidate bvid={bvid} track={track.get('id')} "
                        f"host={host} status={exc.status} reason={exc.reason}"
                    )
                    continue
                except OutboundRequestRejected:
                    last_stage = "outbound_rejected"
                    all_auth_failures = False
                    logger.warning(
                        "bilibili-playurl-failed "
                        f"stage=candidate bvid={bvid} track={track.get('id')} "
                        f"host={host} reason=outbound_rejected"
                    )
                    continue
                except DownloadReadError:
                    last_stage = "read_error"
                    all_auth_failures = False
                    logger.warning(
                        "bilibili-playurl-failed "
                        f"stage=candidate bvid={bvid} track={track.get('id')} "
                        f"host={host} reason=read_error"
                    )
                    continue
                except requests.RequestException as exc:
                    last_stage = f"network_error:{type(exc).__name__}"
                    all_auth_failures = False
                    logger.warning(
                        "bilibili-playurl-failed "
                        f"stage=candidate bvid={bvid} track={track.get('id')} "
                        f"host={host} reason=network_error "
                        f"error={type(exc).__name__}"
                    )
                    continue
                os.replace(temp_path, dest_path)
                logger.info(
                    "bilibili-playurl-downloaded "
                    f"bvid={bvid} track={track.get('id')} host={host} "
                    f"bytes={written} chunks={chunks}"
                )
                return written
        if refresh_attempt == 0 and all_auth_failures:
            last_stage = "refreshing_playurl"
            continue
        break
    logger.warning(
        f"bilibili-playurl-failed stage=all_candidates bvid={bvid} "
        f"reason={last_stage}"
    )
    raise BilibiliPlayurlError(f"bilibili-playurl-failed: reason={last_stage}")
