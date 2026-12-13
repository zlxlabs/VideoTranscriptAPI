#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
FunASR Speaker Recognition Server Client

基于 WebSocket 的转录客户端，支持说话人识别功能。

对齐 funASR server「异步轮询契约 + 准入控制」更新（2026-06-16）：

    上传 ──► 拿 task_id ──► task_status_batch 周期轮询（断线可重连续轮）
      │
      ├─ queue_full（非致命）  → 按 retry_after 退避后整体重投
      ├─ task_expired/not_found→ 凭 file_hash 重投（命中 DB 缓存秒回）
      ├─ 连接中途断开          → 重连后继续轮询，绝不整文件重传
      └─ 终态全集 completed/failed/timed_out/cancelled 都识别，避免无限轮询

设计文档：docs/development/funasr_long_queue_client.md
"""

import json
import sys
import time
import asyncio
import websockets
import hashlib
import base64
import unicodedata
import httpx
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from loguru import logger

from typing import Optional

from ..errors import EmptyTranscriptError
from ..utils.asr_monitor import (
    ASR_ENDPOINT_DISABLED,
    asr_endpoint_enabled,
    resolve_asr_endpoint,
)
from ..utils.logging import load_config
from ..terminology.terminology_db import TerminologyDB, get_terminology_db


# --------------------------------------------------------------------------- #
# 控制流异常：让外层 while 干净分流，避免重复 if/else（DRY）
# --------------------------------------------------------------------------- #
class FunASRQueueFull(Exception):
    """队列满（准入控制拒绝，非致命）。携带 retry_after 秒。"""

    def __init__(self, retry_after, message=""):
        super().__init__(message or "queue_full")
        self.retry_after = retry_after


class FunASRPollMiss(Exception):
    """轮询命中 task_expired / task_not_found，需凭 file_hash 重投。"""


class FunASRConnDropped(Exception):
    """连接中途断开（长任务的预期行为）。重连续轮，不重传。"""


class FunASRFatal(Exception):
    """服务端终态失败（failed/timed_out/cancelled）或致命错误，停止重试。"""


class FunASRTimeout(Exception):
    """单任务总超时（跨所有 phase/retry 的硬上限）。"""


class _RecvTimeout(Exception):
    """单次 recv 超时（内部用，视作连接异常触发重连）。"""


# 钳制边界
_FIRST_DELAY_MIN, _FIRST_DELAY_MAX = 1, 120
_RETRY_AFTER_MIN, _RETRY_AFTER_MAX = 1, 60

# 终态集合（停轮询）
_TERMINAL_FAIL = {"failed", "timed_out", "cancelled"}
_POLL_MISS_ERRORS = {"task_expired", "task_not_found"}
_TERMS_MAX_ITEMS = 50
_TERMS_MAX_ITEM_LENGTH = 64
_TERMS_MAX_TOTAL_LENGTH = 1024

# 与 funasr_spk_server/src/core/config.py 锁定的服务端扩展名白名单保持一致
_ALLOWED_MEDIA_EXTENSIONS = (
    ".wav",
    ".mp3",
    ".mp4",
    ".m4a",
    ".flac",
    ".aac",
    ".ogg",
    ".opus",
    ".webm",
)
_ALLOWED_MEDIA_EXTENSIONS_SET = frozenset(_ALLOWED_MEDIA_EXTENSIONS)


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


class FunASRSpeakerClient:
    """FunASR 说话人识别服务器客户端"""

    def __init__(self, terminology_db: Optional[TerminologyDB] = None):
        self.config = load_config()
        self.terminology_db = terminology_db
        self.server_config = self.config.get("funasr_spk_server", {})
        # 端点只有一个值，与 ASR 监控用的是同一个（issue #430）。
        self.server_url = resolve_asr_endpoint(
            "funasr_spk_server", self.server_config.get("server_url")
        )
        # 上游认证握手（funasr_spk_server PR #60 / c0998b76）用的 JWT，只从受管
        # 配置读取；空值表示没配，服务端要求认证时即拒绝而不是无凭据硬连。
        self.auth_token = self.server_config.get("auth_token") or ""
        self.max_retries = self.server_config.get("max_retries", 3)
        self.retry_delay = self.server_config.get("retry_delay", 5)
        # 异步轮询相关配置（带默认值，向后兼容旧 config）
        self.poll_interval = self.server_config.get("poll_interval", 8)
        self.poll_recv_timeout = self.server_config.get("poll_recv_timeout", 60)
        self.total_timeout = self.server_config.get("total_timeout", 3600)
        self.first_delay_fallback = self.server_config.get("first_delay_fallback", 5)
        self.websocket = None
        self._requested_terms = []
        self._connection_terms = []
        self._terms_count_sent = 0

    # ----------------------------------------------------------------- #
    # 连接管理
    # ----------------------------------------------------------------- #
    async def connect_to_server(self, deadline, probe_terms=True):
        """连接到服务器，完成握手后才算连上。

        ``enabled: false`` 的段不会建立任何连接（issue #457）：在进 try 之前就
        拒绝，不让下面的 "异常则返回 False" 把它变成重试循环。
        """
        if not asr_endpoint_enabled(self.server_config):
            logger.warning(
                f"{ASR_ENDPOINT_DISABLED} section=funasr_spk_server client=skipped"
            )
            raise FunASRFatal(
                f"{ASR_ENDPOINT_DISABLED}: funasr_spk_server.enabled is false, "
                "the endpoint must not be used"
            )
        remaining = self._remaining(deadline, "handshake")
        if probe_terms:
            self._connection_terms = []
            self._terms_count_sent = 0
        try:
            self.websocket = await websockets.connect(
                self.server_url,
                open_timeout=min(10, remaining),
                ping_interval=60,
                ping_timeout=120,
                close_timeout=60,
                max_size=10 * 1024 * 1024, compression=None,
            )
            welcome_message = await self._complete_handshake(
                await self.receive_message(deadline, timeout=10, phase="welcome"),
                deadline,
            )
            logger.debug(
                f"接收到服务器欢迎消息: {welcome_message.get('data', {}).get('message', '')}"
            )

            if probe_terms and self._requested_terms:
                welcome_data = welcome_message.get("data")
                ws_capabilities = (
                    welcome_data.get("capabilities")
                    if isinstance(welcome_data, dict)
                    else None
                )
                if await self._supports_terms(ws_capabilities, deadline):
                    self._connection_terms = list(self._requested_terms)

            logger.info("FunASR 服务器连接成功")
            return True
        except (FunASRTimeout, FunASRFatal):
            # 认证失败/超时不是可重试的连接错误：上抛给调用方终止本任务。
            raise
        except Exception as e:
            if self.websocket is None and remaining <= 10 and isinstance(e, TimeoutError):
                raise FunASRTimeout("FUNASR-DEADLINE-EXCEEDED: handshake") from e
            self._remaining(deadline, "connect")
            logger.error(f"连接 FunASR 服务器失败: {e}")
            return False

    async def _complete_handshake(self, message, deadline):
        """按上游两种握手分流，返回首帧或认证后的 ``connected`` 帧。

        上游 funasr_spk_server PR #60（c0998b76）定下的顺序：

            server -> auth_required
            client -> {"type": "auth", "data": {"token": "<JWT>"}}
            server -> auth_success
            server -> connected

        未开启认证的服务端首帧就是 ``connected``，路径与旧行为一致。只有拿到
        ``connected`` 才返回，业务帧之后才能发——不把 auth_required/auth_success
        当成可继续的欢迎消息。凭据只从受管配置读，且不得进日志。

        异常：FunASRFatal（无凭据/被拒/协议不符）、由 receive_message 上抛的
        截止时间与接收超时。
        """
        frame_type = message.get("type")
        if frame_type == "connected":
            return message
        if frame_type != "auth_required":
            logger.warning(f"funasr-handshake-unexpected type={frame_type}")
            raise FunASRFatal(
                f"FUNASR_PROTOCOL_ERROR: unexpected handshake frame {frame_type!r}"
            )

        if not self.auth_token:
            logger.warning("funasr-auth-rejected reason=auth_token_missing")
            raise FunASRFatal("funasr-auth-rejected reason=auth_token_missing")
        await self.send_message(
            {"type": "auth", "data": {"token": self.auth_token}}, deadline
        )
        auth_result = await self.receive_message(deadline, timeout=10, phase="auth")
        if auth_result.get("type") != "auth_success":
            reason = auth_result.get("type")
            logger.warning(f"funasr-auth-rejected reason={reason}")
            raise FunASRFatal(f"funasr-auth-rejected reason={reason}")

        connected = await self.receive_message(deadline, timeout=10, phase="connected")
        if connected.get("type") != "connected":
            logger.warning(
                f"funasr-handshake-unexpected type={connected.get('type')} after=auth_success"
            )
            raise FunASRFatal(
                "FUNASR_PROTOCOL_ERROR: auth_success was not followed by connected"
            )
        return connected

    async def connect_with_retry(self, deadline, probe_terms=True):
        """带重试的连接"""
        for attempt in range(self.max_retries):
            if await self.connect_to_server(deadline, probe_terms=probe_terms):
                return True
            await self.disconnect_from_server(deadline)
            if attempt < self.max_retries - 1:
                await self._sleep_within(2**attempt, deadline)
        return False

    @staticmethod
    def _capabilities_url(server_url):
        parsed = urlsplit(server_url)
        scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme)
        if scheme is None:
            raise ValueError("unsupported FunASR WebSocket URL scheme")
        base_path = parsed.path.rstrip("/")
        return urlunsplit((scheme, parsed.netloc, f"{base_path}/capabilities", "", ""))

    @staticmethod
    def _capability_error(capabilities):
        if not isinstance(capabilities, dict) or "schema_version" not in capabilities:
            return "capabilities_missing"
        if type(capabilities["schema_version"]) is not int or capabilities["schema_version"] != 1:
            return "schema_version_unsupported"
        features = capabilities.get("features")
        if not isinstance(features, dict) or "terms" not in features:
            return "terms_feature_missing"
        if features["terms"] is not True:
            return "terms_disabled"
        capability_id = capabilities.get("capability_id")
        if not isinstance(capability_id, str) or not capability_id.strip():
            return "capability_id_missing"
        return None

    async def _supports_terms(self, ws_capabilities, deadline):
        """Fail closed unless HTTP and this WebSocket connection agree."""
        async def fetch():
            async with httpx.AsyncClient(follow_redirects=True) as client:
                self._remaining(deadline, "terms")
                return await client.get(self._capabilities_url(self.server_url))

        try:
            response = await self._wait_within(fetch, deadline, "terms")
            response.raise_for_status()
        except FunASRTimeout:
            raise
        except Exception:
            logger.warning("terms_not_supported reason=capabilities_http_error")
            return False

        try:
            http_capabilities = response.json()
        except Exception:
            logger.warning("terms_not_supported reason=capabilities_http_non_json")
            return False

        for capabilities in (http_capabilities, ws_capabilities):
            reason = self._capability_error(capabilities)
            if reason:
                logger.warning(f"terms_not_supported reason={reason}")
                return False
        if http_capabilities["capability_id"] != ws_capabilities["capability_id"]:
            logger.warning("terms_not_supported reason=capability_id_mismatch")
            return False
        return True

    @staticmethod
    def _prepare_terms(raw_terms):
        """Normalize and clip correct spellings to FunASR effective limits."""
        terms = []
        seen = set()
        total_length = 0
        dropped = 0
        for raw_term in raw_terms:
            if not isinstance(raw_term, str):
                dropped += 1
                continue
            term = " ".join(unicodedata.normalize("NFKC", raw_term).split())
            if not term or len(term) > _TERMS_MAX_ITEM_LENGTH or term in seen:
                dropped += 1
                continue
            if len(terms) >= _TERMS_MAX_ITEMS or total_length + len(term) > _TERMS_MAX_TOTAL_LENGTH:
                dropped += 1
                continue
            terms.append(term)
            seen.add(term)
            total_length += len(term)
        if dropped:
            logger.info(
                f"terms_clipped dropped_count={dropped} accepted_count={len(terms)}"
            )
        return terms

    def _add_terms(self, request):
        if self._connection_terms:
            request["data"]["terms"] = list(self._connection_terms)
            self._terms_count_sent = len(self._connection_terms)

    async def disconnect_from_server(self, deadline, *, abort=False):
        """Close within budget, or abort without waiting if cancelled."""
        ws, self.websocket = self.websocket, None
        if ws is None:
            return
        if abort or time.monotonic() >= deadline:
            ws.transport.abort()
            return
        closed = False
        try:
            await self._wait_within(ws.close, deadline, "close")
            closed = True
        except FunASRTimeout:
            raise
        except Exception as e:
            logger.debug(f"断开连接时忽略异常: {e}")
        finally:
            if not closed:
                ws.transport.abort()

    def calculate_file_hash(self, file_path):
        """计算文件哈希"""
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    # ----------------------------------------------------------------- #
    # 收发
    # ----------------------------------------------------------------- #
    async def send_message(self, message, deadline):
        """发送消息到服务器"""
        message_json = json.dumps(message, ensure_ascii=False)
        await self._wait_within(lambda: self.websocket.send(message_json), deadline, "send")

    async def receive_message(self, deadline, timeout=30, phase="receive"):
        """Use the shorter of the receive timeout and the remaining budget."""
        try:
            raw = await self._wait_within(self.websocket.recv, deadline, phase, timeout)
        except TimeoutError as e:
            raise _RecvTimeout(f"接收消息超时 ({timeout}秒)") from e
        return json.loads(raw)

    # ----------------------------------------------------------------- #
    # 报文解析辅助
    # ----------------------------------------------------------------- #
    @staticmethod
    def _parse_first_delay(data, fallback):
        """从 task_queued 回执解析首轮延迟（秒），兼容旧 minutes 字段。"""
        seconds = data.get("estimated_wait_seconds")
        if seconds is None:
            minutes = data.get("estimated_wait_minutes")
            seconds = minutes * 60 if minutes is not None else fallback
        return _clamp(int(seconds), _FIRST_DELAY_MIN, _FIRST_DELAY_MAX)

    def _queue_full(self, message):
        """把 queue_full 报文转成 FunASRQueueFull（兼容 data/顶层字段）。"""
        data = message.get("data", {}) or {}
        retry_after = data.get("retry_after", message.get("retry_after"))
        if retry_after is None:
            retry_after = self.retry_delay
        retry_after = _clamp(int(retry_after), _RETRY_AFTER_MIN, _RETRY_AFTER_MAX)
        return FunASRQueueFull(retry_after, message=str(data.get("message", "queue_full")))

    @staticmethod
    def _is_queue_full(message):
        """queue_full 是独立类型，也兼容 error 字段里带 queue_full 标记。"""
        if message.get("type") == "queue_full":
            return True
        if message.get("type") == "error":
            data = message.get("data", {}) or {}
            blob = f"{data.get('error', '')}{data.get('code', '')}"
            return "queue_full" in blob
        return False

    @staticmethod
    def _validate_media_format(file_path):
        """Enforce the FunASR server extension whitelist before transmitting."""
        path = Path(file_path)
        suffix = path.suffix.lower()
        if suffix not in _ALLOWED_MEDIA_EXTENSIONS_SET:
            ext_label = suffix or "<none>"
            allowed = ", ".join(_ALLOWED_MEDIA_EXTENSIONS)
            logger.warning(
                f"funasr-unsupported-media-format ext={ext_label} file={path.name}"
            )
            raise FunASRFatal(
                f"funasr-unsupported-media-format: unsupported media format {ext_label!r} "
                f"for FunASR upload; supported extensions: {allowed}"
            )

    async def _submit(self, file_path, file_size, file_hash, output_format, force_refresh, deadline):
        """发起 upload_request 并完成上传。

        返回:
            {"kind": "result", "result": <dict>}                 缓存命中或快速完成
            {"kind": "task", "task_id": <str>, "first_delay": <int>}  已入队待轮询
        异常: FunASRQueueFull / FunASRPollMiss / FunASRFatal
        """
        self._validate_media_format(file_path)
        if file_size > 5 * 1024 * 1024:  # >5MB 使用分片
            return await self._upload_chunked(
                file_path, file_size, file_hash, output_format, force_refresh, deadline
            )
        return await self._upload_single(
            file_path, file_size, file_hash, output_format, force_refresh, deadline
        )

    def _post_upload_outcome(self, response, task_id):
        """解析上传回执；入队或完成推送必须绑定 upload_ready 的 task_id。"""
        rtype = response.get("type")
        if rtype == "upload_complete":
            return {"kind": "task", "task_id": None, "first_delay": self.first_delay_fallback}
        if rtype in ("task_queued", "task_complete"):
            data = response.get("data", {}) or {}
            if data.get("task_id") != task_id:
                raise FunASRFatal("FUNASR_PROTOCOL_ERROR: upload task_id mismatch or missing")
            if rtype == "task_queued":
                return {
                    "kind": "task",
                    "task_id": task_id,
                    "first_delay": self._parse_first_delay(data, self.first_delay_fallback),
                }
            return {"kind": "result", "result": data["result"]}
        if self._is_queue_full(response):
            raise self._queue_full(response)
        if rtype == "error":
            raise self._classify_error(response)
        raise Exception(f"上传完成后收到意外响应: {response}")

    def _classify_error(self, response):
        """error 报文 → PollMiss / Fatal。"""
        data = response.get("data", {}) or {}
        err = data.get("error") or data.get("message", "")
        if err in _POLL_MISS_ERRORS:
            return FunASRPollMiss(err)
        return FunASRFatal(f"转录失败: {err}")

    async def _upload_single(
        self, file_path, file_size, file_hash, output_format, force_refresh, deadline
    ):
        """单文件上传"""
        logger.info("使用单文件上传模式")

        request = {
            "type": "upload_request",
            "data": {
                "file_name": file_path.name,
                "file_size": file_size,
                "file_hash": file_hash,
                "output_format": output_format,
                "force_refresh": force_refresh,
            },
        }
        self._add_terms(request)
        await self.send_message(request, deadline)
        response = await self.receive_message(deadline)

        if response.get("type") == "task_complete":
            logger.info("使用缓存结果")
            return {"kind": "result", "result": response["data"]["result"]}
        if self._is_queue_full(response):
            raise self._queue_full(response)
        if response.get("type") != "upload_ready":
            if response.get("type") == "error":
                raise self._classify_error(response)
            raise Exception(f"上传请求失败: {response}")

        task_id = response["data"]["task_id"]
        logger.info(f"获得任务ID: {task_id}")

        with open(file_path, "rb") as f:
            file_data = f.read()

        await self.send_message({
            "type": "upload_data",
            "data": {
                "task_id": task_id,
                "file_data": base64.b64encode(file_data).decode(),
            },
        }, deadline)
        outcome = self._post_upload_outcome(await self.receive_message(deadline), task_id)
        if outcome["kind"] == "task" and outcome["task_id"] is None:
            outcome["task_id"] = task_id
        return outcome

    async def _upload_chunked(
        self, file_path, file_size, file_hash, output_format, force_refresh, deadline
    ):
        """分片上传"""
        chunk_size = 1024 * 1024  # 1MB分片
        total_chunks = (file_size + chunk_size - 1) // chunk_size
        logger.info(f"使用分片上传模式（{total_chunks}个分片）")

        request = {
            "type": "upload_request",
            "data": {
                "file_name": file_path.name,
                "file_size": file_size,
                "file_hash": file_hash,
                "chunk_size": chunk_size,
                "total_chunks": total_chunks,
                "upload_mode": "chunked",
                "output_format": output_format,
                "force_refresh": force_refresh,
            },
        }
        self._add_terms(request)
        await self.send_message(request, deadline)
        response = await self.receive_message(deadline)

        if response.get("type") == "task_complete":
            logger.info("使用缓存结果")
            return {"kind": "result", "result": response["data"]["result"]}
        if self._is_queue_full(response):
            raise self._queue_full(response)
        if response.get("type") != "upload_ready":
            if response.get("type") == "error":
                raise self._classify_error(response)
            raise Exception(f"分片上传请求失败: {response}")

        task_id = response["data"]["task_id"]
        logger.info(f"获得任务ID: {task_id}")

        with open(file_path, "rb") as f:
            for chunk_index in range(total_chunks):
                chunk_data = f.read(chunk_size)
                await self.send_message({
                    "type": "upload_chunk",
                    "data": {
                        "task_id": task_id,
                        "chunk_index": chunk_index,
                        "chunk_size": len(chunk_data),
                        "chunk_hash": hashlib.md5(chunk_data).hexdigest(),
                        "chunk_data": base64.b64encode(chunk_data).decode(),
                        "is_last": chunk_index == total_chunks - 1,
                    },
                }, deadline)
                chunk_response = await self.receive_message(deadline, timeout=60)
                if chunk_response.get("type") != "chunk_received":
                    raise Exception(f"分片 {chunk_index} 上传失败: {chunk_response}")
                progress = chunk_response.get("data", {}).get("progress", 0)
                logger.info(f"上传进度: {progress:.1f}% ({chunk_index + 1}/{total_chunks})")

        logger.info("所有分片上传完成，等待处理...")
        first_response = await self.receive_message(deadline)
        return await self._finalize_with_retry(task_id, first_response, deadline)

    async def _finalize_with_retry(self, task_id, response, deadline):
        """解析分片上传后的响应；queue_full 时发 finalize_upload 重试（不重传字节）。

        分片场景下 server 在 queue_full 时保留 session + 已落地文件（按 task_id 存
        handler 级，跨连接存活），客户端只需重发轻量的 finalize_upload 即可重新走准入，
        避免重传整个大文件。session 丢失（error）则交由上层凭 file_hash 整体重投。

        异常: FunASRPollMiss（session 丢失→重投）/ FunASRFatal / FunASRTimeout
        """
        while True:
            if self._is_queue_full(response):
                qf = self._queue_full(response)
                if time.monotonic() + qf.retry_after >= deadline:
                    raise FunASRTimeout("FUNASR-DEADLINE-EXCEEDED: finalize retry")
                logger.info(
                    f"分片队列满，{qf.retry_after}秒后发 finalize_upload 重试（不重传）"
                )
                await self._sleep_within(qf.retry_after, deadline)
                await self.send_message({
                    "type": "finalize_upload",
                    "data": {"task_id": task_id},
                }, deadline)
                response = await self.receive_message(deadline, phase="finalize_upload")
                continue

            if response.get("type") == "error":
                data = response.get("data", {}) or {}
                logger.info(f"finalize 失败({data.get('error')})，凭 file_hash 重投")
                raise FunASRPollMiss(data.get("error", "finalize_failed"))

            outcome = self._post_upload_outcome(response, task_id)
            if outcome["kind"] == "task" and outcome["task_id"] is None:
                outcome["task_id"] = task_id
            return outcome

    async def _poll(self, task_id, first_delay, deadline):
        """周期轮询单个 task_id 直到终态。

        返回 result（dict 或 srt 字符串）。
        异常: FunASRFatal / FunASRPollMiss / FunASRConnDropped / FunASRTimeout
        """
        if first_delay:
            await self._sleep_within(_clamp(int(first_delay), 0, _FIRST_DELAY_MAX), deadline)

        while True:
            try:
                await self.send_message({
                    "type": "task_status_batch",
                    "data": {"task_ids": [task_id]},
                }, deadline)
                message = await self.receive_message(deadline, timeout=self.poll_recv_timeout, phase="poll")
            except _RecvTimeout as e:
                logger.warning(f"轮询响应超时，触发重连: {e}")
                raise FunASRConnDropped(str(e))
            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                logger.warning(f"轮询期间连接断开，将重连续轮: {e}")
                raise FunASRConnDropped(str(e))

            done = self._handle_poll_message(message, task_id)
            if done is not None:
                self._remaining(deadline, "poll completed")
                return done
            if message.get("type") == "task_status_batch":
                await self._sleep_within(self.poll_interval, deadline)

    def _handle_poll_message(self, message, task_id):
        """解析轮询期间收到的一条消息。

        返回 result 表示终态完成；返回 None 表示继续轮询。
        终态失败/poll-miss 直接抛异常。
        """
        rtype = message.get("type")

        if rtype == "task_status_batch":
            data = message.get("data", {}) or {}
            items = data.get("items", []) or []
            item = next((it for it in items if it.get("task_id") == task_id), None)
            if item is None:
                raise FunASRFatal("FUNASR_PROTOCOL_ERROR: task_status_batch omitted task_id")
            status = item.get("status")
            if status == "completed":
                result = item.get("result") or item.get("srt_content")
                if not result:
                    raise FunASRFatal("completed task has empty result")
                logger.info("转录完成")
                return result
            if status in _TERMINAL_FAIL:
                raise FunASRFatal(f"转录失败({status}): {item.get('error')}")
            if status is None and item.get("error") in _POLL_MISS_ERRORS:
                raise FunASRPollMiss(item["error"])
            if status in ("pending", "processing"):
                return None
            raise FunASRFatal(f"FUNASR_PROTOCOL_ERROR: unknown task status {status!r}")

        if rtype == "task_complete":
            data = message.get("data", {}) or {}
            if not data.get("task_id"):
                raise FunASRFatal("FUNASR_PROTOCOL_ERROR: task_complete missing task_id")
            if data["task_id"] != task_id:
                return None
            logger.info("收到 task_complete 推送，转录完成")
            return data["result"]
        if self._is_queue_full(message):
            raise self._queue_full(message)
        if rtype == "error":
            raise self._classify_error(message)
        if rtype in ("task_progress", "task_queued", "chunk_received", "upload_complete"):
            data = message.get("data", {}) or {}
            logger.debug(f"轮询期间杂音消息 {rtype}: {data.get('message', '')}")
            return None
        logger.debug(f"轮询期间未知消息，忽略: {rtype}")
        return None

    # ----------------------------------------------------------------- #
    # 主入口
    # ----------------------------------------------------------------- #
    async def transcribe_with_speaker_recognition(
        self, audio_path, output_format="json", force_refresh=False
    ):
        """
        使用说话人识别功能进行转录（对齐异步轮询契约）。

        参数:
            audio_path: 音频文件路径
            output_format: 输出格式 ("json" 或 "srt")
            force_refresh: 是否强制刷新缓存

        返回:
            dict: 转录结果，包含说话人信息
        """
        start_time = time.monotonic()
        deadline = start_time + self.total_timeout
        self._remaining(deadline, "transcribe")
        audio_path = Path(audio_path)
        self._validate_media_format(audio_path)
        file_size = audio_path.stat().st_size
        file_hash = self.calculate_file_hash(audio_path)

        if self.server_config.get("send_terms", False):
            term_db = (
                self.terminology_db
                if self.terminology_db is not None
                else get_terminology_db()
            )
            self._requested_terms = self._prepare_terms(term_db.export_correct_terms())
        else:
            self._requested_terms = []
        self._terms_count_sent = 0

        task_id = None          # 已入队任务；断线重连时保留以避免重传
        first_delay = 0
        unexpected_errors = 0
        caller_exception = sys.exception()

        while True:
            try:
                if not await self.connect_with_retry(deadline, probe_terms=task_id is None):
                    raise Exception("无法连接到 FunASR 服务器")

                outcome = None
                if task_id is None:
                    outcome = await self._submit(
                        audio_path, file_size, file_hash, output_format, force_refresh, deadline
                    )
                if outcome is not None and outcome["kind"] == "result":
                    result = outcome["result"]
                else:
                    if outcome is not None:
                        task_id = outcome["task_id"]
                        first_delay = outcome["first_delay"]
                    result = await self._poll(task_id, first_delay, deadline)
                await self.disconnect_from_server(deadline)
                return self._finalize(result, start_time, deadline)

            except FunASRFatal:
                raise  # 服务端终态失败，重试无意义
            except FunASRQueueFull as e:
                unexpected_errors = 0
                task_id = None  # 未被准入，无任务，需整体重投
                logger.info(f"队列满，{e.retry_after}秒后重投（非致命）")
                await self._sleep_within(e.retry_after, deadline)
            except FunASRPollMiss as e:
                unexpected_errors = 0
                task_id = None  # 任务已过期/不存在 → 凭 file_hash 重投
                logger.info(f"轮询未命中({e})，凭 file_hash 重投")
                await self._sleep_within(1, deadline)
            except (FunASRConnDropped, _RecvTimeout) as e:
                unexpected_errors = 0
                first_delay = 0  # 已等过，重连立即轮询；task_id 保留，不重传
                logger.info(f"连接中断({e})，重连后继续轮询，不重传")
                await self._sleep_within(1, deadline)
            except FunASRTimeout:
                raise
            except Exception as e:
                unexpected_errors += 1
                logger.error(
                    f"转录过程出错 (连续第 {unexpected_errors} 次): {e}"
                )
                if unexpected_errors > self.max_retries:
                    raise
                first_delay = 0  # 若已有 task_id 则续轮，否则重投
                await self._sleep_within(self.retry_delay, deadline)
            finally:
                # Ignore an exception already being handled by the caller.
                exc = sys.exception()
                abort = exc is not caller_exception and isinstance(exc, asyncio.CancelledError)
                await self.disconnect_from_server(deadline, abort=abort)

    @staticmethod
    def _remaining(deadline, phase):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FunASRTimeout(f"FUNASR-DEADLINE-EXCEEDED: {phase}")
        return remaining

    async def _wait_within(self, operation, deadline, phase, timeout=None):
        remaining = self._remaining(deadline, phase)
        capped = timeout is None or remaining <= timeout
        try:
            async with asyncio.timeout(remaining if capped else timeout):
                result = await operation()
        except TimeoutError as e:
            if capped:
                raise FunASRTimeout(f"FUNASR-DEADLINE-EXCEEDED: {phase}") from e
            self._remaining(deadline, phase)
            raise
        self._remaining(deadline, phase)
        return result

    async def _sleep_within(self, seconds, deadline):
        remaining = self._remaining(deadline, "sleep")
        await asyncio.sleep(min(seconds, remaining))
        self._remaining(deadline, "sleep")

    def _finalize(self, result, start_time, deadline):
        """校验并记录转录结果。"""
        if not result:
            raise Exception("未收到转录结果")
        if isinstance(result, dict):
            if self._terms_count_sent:
                metadata = result.get("metadata")
                context_applied = (
                    metadata.get("context_applied")
                    if isinstance(metadata, dict)
                    else None
                )
                terms_count = metadata.get("terms_count") if isinstance(metadata, dict) else None
                if context_applied is not True or type(terms_count) is not int or terms_count != self._terms_count_sent:
                    logger.error(
                        "terms_metadata_mismatch "
                        f"context_applied={context_applied!r} "
                        f"terms_count={terms_count!r} "
                        f"expected_terms_count={self._terms_count_sent}"
                    )
            processing_time = time.monotonic() - start_time
            logger.info(
                f"转录完成: {len(result.get('segments', []))} 个片段, "
                f"{len(result.get('speakers', []))} 个说话人, "
                f"总耗时 {processing_time:.2f}秒"
            )
        self._remaining(deadline, "finalize result")
        return result

    # ----------------------------------------------------------------- #
    # 结果格式化 / 同步接口
    # ----------------------------------------------------------------- #
    def format_transcript_with_speakers(self, transcription_result):
        """
        格式化带说话人的转录文本

        参数:
            transcription_result: FunASR服务器返回的转录结果

        返回:
            str: 格式化后的文本
        """
        segments = transcription_result.get("segments", [])
        if not segments:
            return ""

        formatted_text = []
        current_speaker = None
        current_text = []

        for segment in segments:
            speaker = segment.get("speaker", "Unknown")
            text = segment.get("text", "").strip()

            if not text:
                continue

            if speaker != current_speaker:
                if current_text:
                    formatted_text.append(f"{current_speaker}：{''.join(current_text)}")
                current_speaker = speaker
                current_text = [text]
            else:
                current_text.append(text)

        if current_text:
            formatted_text.append(f"{current_speaker}：{''.join(current_text)}")

        return "\n\n".join(formatted_text)

    def transcribe_sync(self, audio_path, output_format="json", force_refresh=False):
        """
        同步接口：使用说话人识别功能进行转录

        参数:
            audio_path: 音频文件路径
            output_format: 输出格式 ("json" 或 "srt")
            force_refresh: 是否强制刷新缓存

        返回:
            dict: 包含转录结果和格式化文本的字典
        """
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(
                self.transcribe_with_speaker_recognition(
                    audio_path, output_format, force_refresh
                )
            )
            formatted_text = self.format_transcript_with_speakers(result)
            if not formatted_text.strip():
                raise EmptyTranscriptError()
            return {"transcription_result": result, "formatted_text": formatted_text}
        finally:
            loop.close()
