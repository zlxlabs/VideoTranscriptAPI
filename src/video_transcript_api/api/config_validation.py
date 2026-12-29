"""Production configuration validation plus startup-parse rehearsal
(dry-running the parsers a real boot will invoke, without side effects).

Split verbatim out of api/context.py; re-exported there for backward
compatibility.
"""

import ipaddress
import math
import os
import re
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..i18n import t
from ..utils.asr_monitor import resolve_asr_endpoint
from ..utils.logging import load_config, setup_logger

logger = setup_logger("config_validation")

# ASR 死配置的迁移诊断标记（issue #457）。
ASR_CONFIG_KEY_REMOVED = "asr-config-key-removed"
# CapsWriter 并发上限配置校验失败标记（issue #601）。
CAPSW_CONCURRENCY_INVALID = "CAPSW_CONCURRENCY_INVALID"

# 已删除且不再有任何真实消费者的键 -> 迁移提示。两个键都只有"被读取"的假
# 消费者：
#   connection_timeout：两个客户端都不传给 SDK（SDK 用自己的连接超时），唯一
#       读取方是容量预检脚本；
#   enable_hot_words：读进 Config 后再没有被使用，锁定版 SDK 也没有这个开关。
# 合法值只警告并剔除，不阻断启动：既有部署（含仓内容量预检脚本）仍写着它。
_REMOVED_ASR_KEYS = {
    "connection_timeout": "no client forwards it to the SDK; remove it",
    "enable_hot_words": "the locked SDK has no hot-word switch; remove it",
}


class ConfigError(ValueError):
    """Raised when production configuration is missing or invalid."""


class ApiError(HTTPException):
    """HTTP error with a stable code and a localized string detail."""

    def __init__(self, status_code: int, error_code: str, **values: str) -> None:
        self.error_code = error_code
        detail = t(f"error.{error_code}", **values)
        super().__init__(status_code=status_code, detail=detail)


def install_api_error_handlers(app) -> None:
    """Add stable error codes to JSON API HTTP errors; leave validation 422 intact."""

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code < 200 or exc.status_code in (204, 304):
            return Response(status_code=exc.status_code, headers=exc.headers)
        if isinstance(exc, ApiError):
            return JSONResponse(
                {"detail": exc.detail, "error_code": exc.error_code},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        if request.url.path == "/api" or request.url.path.startswith("/api/"):
            error_code = {
                404: "resource_not_found",
                405: "method_not_allowed",
            }.get(exc.status_code, "api_error")
            return JSONResponse(
                {"detail": exc.detail, "error_code": error_code},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        return JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )


def _require_dict(config: dict, key: str) -> dict:
    value = config.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be an object")
    return value


def _require_non_empty(section: dict, field: str, path: str) -> str:
    value = section.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path} must be a non-empty string")
    return value


_WHITESPACE_PATTERN = re.compile(r"\s")


def _require_no_whitespace(value: str, path: str) -> None:
    """真实鉴权 transcription.py::verify_token 用
    `authorization.split()`（按任意空白切分，无参数形式）要求
    `Bearer <token>` 恰好切成两段。token 本身含任意空白字符（含前导/尾随/
    内部空格、tab、换行）会让这个请求永远无法凑出恰好两段——不是运行时
    偶发失败，而是这个 token 从写入配置那一刻起就永久无法通过鉴权。
    legacy 单 token 模式下整个 API 会被锁死，多用户模式下则是对应用户被
    锁死；但 `_require_non_empty` 只查 strip 后非空，对此完全没有察觉，
    --check-config 会绿灯放行一个实际上鉴权不了的配置。这里在非空校验
    之外单独拦截，错误信息只指名字段路径，不回显 token 值本身，避免把
    敏感凭证写进日志/终端。"""
    if _WHITESPACE_PATTERN.search(value):
        raise ConfigError(f"{path} must not contain whitespace characters")


# 公开示例配置逐字展示的占位令牌（config/config.example.jsonc 与 README.md /
# README.en.md 用的是同一个字面量）。自托管实例从示例配置起步时往往原样保留
# 这个值，而 api.auth_token 在多用户模式下仍然是所有者控制面身份（见
# utils/accounts/user_manager.py::validate_token 的单 token 回退分支），保留
# 占位值等于把所有者身份公开给所有读过示例文件的人。示例配置本身不可用，
# 因此预检阶段就拒绝，而不是等到第一次带 Bearer 请求才暴露。
_PUBLIC_EXAMPLE_AUTH_TOKENS = frozenset({"your-auth-token-here"})


def _reject_public_example_token(value: str, path: str) -> None:
    """错误信息只指名字段路径与出处，不回显令牌值本身。"""
    if value in _PUBLIC_EXAMPLE_AUTH_TOKENS:
        raise ConfigError(
            f"{path} uses the public example token shipped in "
            "config/config.example.jsonc; set a unique secret"
        )


def _reject_unknown(section: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(section) - allowed)
    if unknown:
        raise ConfigError(f"{path}.{unknown[0]} is not a supported field")


_SINGLE_LABEL_SERVICE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


def _allows_cookiecloud_http(hostname: str) -> bool:
    """True only for plaintext HTTP targets on the deploying host itself.

    CookieCloud commonly runs as a sibling container reached through a
    single-label compose service name. Forcing HTTPS there only pushed
    operators to expose it over the public loopback. Private network ranges,
    public FQDNs and public IPs still need TLS so credentials never cross a
    network in plaintext.
    """
    host = (hostname or "").lower().rstrip(".")
    if host in ("localhost", "host.docker.internal"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # A single label cannot be a public FQDN, so it is a local service name.
        return _SINGLE_LABEL_SERVICE_NAME.fullmatch(host) is not None


def _validate_bilibili_config(config: dict) -> None:
    """Validate opt-in Bilibili subtitle and CookieCloud settings."""
    bbdown = config.get("bbdown")
    if bbdown is None:
        return
    if not isinstance(bbdown, dict):
        raise ConfigError("bbdown must be an object")
    if "subtitle_enabled" in bbdown and not isinstance(
        bbdown["subtitle_enabled"], bool
    ):
        raise ConfigError("bbdown.subtitle_enabled must be a boolean")
    bbdown.setdefault("subtitle_enabled", True)

    if "cookiecloud" not in bbdown:
        return
    cookiecloud = bbdown["cookiecloud"]
    if not isinstance(cookiecloud, dict):
        raise ConfigError("bbdown.cookiecloud must be an object")
    _reject_unknown(
        cookiecloud,
        {"enabled", "url", "uuid", "password", "ttl_seconds"},
        "bbdown.cookiecloud",
    )
    if "enabled" in cookiecloud and not isinstance(cookiecloud["enabled"], bool):
        raise ConfigError("bbdown.cookiecloud.enabled must be a boolean")
    if "ttl_seconds" in cookiecloud:
        ttl = cookiecloud["ttl_seconds"]
        if (
            not isinstance(ttl, (int, float))
            or isinstance(ttl, bool)
            or not math.isfinite(ttl)
            or ttl <= 0
        ):
            raise ConfigError("bbdown.cookiecloud.ttl_seconds must be positive")
    if cookiecloud.get("enabled") is not True:
        return
    url = _require_non_empty(cookiecloud, "url", "bbdown.cookiecloud.url")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ConfigError("bbdown.cookiecloud.url must be an http(s) URL")
    if parsed.scheme.lower() == "http" and not _allows_cookiecloud_http(parsed.hostname):
        raise ConfigError(
            "bbdown.cookiecloud.url requires HTTPS except on the same host "
            "(loopback, host.docker.internal or a single-label service name)"
        )
    _require_non_empty(cookiecloud, "uuid", "bbdown.cookiecloud.uuid")
    _require_non_empty(cookiecloud, "password", "bbdown.cookiecloud.password")
    if "ttl_seconds" not in cookiecloud:
        raise ConfigError("bbdown.cookiecloud.ttl_seconds must be positive")


def validate_config(config: Any) -> dict:
    """Validate lifecycle-critical fields without connecting to any backend."""
    if not isinstance(config, dict):
        raise ConfigError("configuration root must be an object")

    api = _require_dict(config, "api")
    _reject_unknown(api, {"host", "port", "auth_token"}, "api")
    _require_non_empty(api, "host", "api.host")
    auth_token = _require_non_empty(api, "auth_token", "api.auth_token")
    _require_no_whitespace(auth_token, "api.auth_token")
    _reject_public_example_token(auth_token, "api.auth_token")
    port = api.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError("api.port must be an integer between 1 and 65535")

    concurrent = _require_dict(config, "concurrent")
    _reject_unknown(
        concurrent,
        {"max_workers", "queue_size", "llm_max_workers", "task_wallclock_seconds"},
        "concurrent",
    )
    concurrent.setdefault("task_wallclock_seconds", 86400)
    for field in ("max_workers", "queue_size", "llm_max_workers", "task_wallclock_seconds"):
        value = concurrent.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ConfigError(f"concurrent.{field} must be a positive integer")

    storage = _require_dict(config, "storage")
    _reject_unknown(
        storage,
        {
            "cache_dir",
            "workspace_dir",
            "temp_dir",
            "audit_db",
            "temp_retention_hours",
            "cache_retention_days",
            "task_status_retention_days",
            "audit_log_retention_days",
            "max_download_size_mb",
            "upload_limits",
        },
        "storage",
    )
    for field in ("cache_dir", "workspace_dir", "temp_dir"):
        _require_non_empty(storage, field, f"storage.{field}")
    for field in (
        "cache_retention_days",
        "task_status_retention_days",
        "audit_log_retention_days",
    ):
        if field in storage:
            value = storage[field]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ConfigError(f"storage.{field} must be a non-negative integer")
    if "temp_retention_hours" in storage:
        value = storage["temp_retention_hours"]
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or value < 0
        ):
            raise ConfigError(
                "storage.temp_retention_hours must be a non-negative number"
            )
    if "audit_db" in storage:
        _require_non_empty(storage, "audit_db", "storage.audit_db")
    if "max_download_size_mb" in storage:
        value = storage["max_download_size_mb"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(
                "storage.max_download_size_mb must be a non-negative integer"
            )
    upload_limits = storage.get("upload_limits")
    if upload_limits is not None:
        upload_limits = _require_dict(storage, "upload_limits")
        _reject_unknown(
            upload_limits,
            {"max_file_mib", "max_media_hours", "receive_concurrency", "upload_temp_budget_mib"},
            "storage.upload_limits",
        )
        for field in ("max_file_mib", "max_media_hours", "upload_temp_budget_mib"):
            value = upload_limits.get(field)
            if value is not None and (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ConfigError(
                    f"storage.upload_limits.{field} must be a positive finite number or null"
                )
        concurrency = upload_limits.get("receive_concurrency")
        if concurrency is not None and (
            not isinstance(concurrency, int)
            or isinstance(concurrency, bool)
            or concurrency <= 0
        ):
            raise ConfigError(
                "storage.upload_limits.receive_concurrency must be a positive integer or null"
            )

    # llm is required, not optional-like the backend_sections below: unlike
    # ASR backends (which stay dormant when disabled/absent), RuntimeContext
    # .start() unconditionally constructs LLMCoordinator -> LLMConfig
    # .from_dict(), which reads api_key/base_url/calibrate_model/
    # summary_model via hard `llm_config["..."]` subscripts with no `.get`
    # default (see llm/core/config.py). A config missing the llm section, or
    # missing any one of these four keys, previously passed
    # `--check-config` clean and only crashed with a bare KeyError the first
    # time a real lifespan called RuntimeContext.start() -- a boot-fatal gap
    # behind a green preflight. This system has no supported "no LLM"
    # deployment mode; the per-task calibrate/summarize switches are
    # request-level only and do not change this.
    llm_section = _require_dict(config, "llm")
    for field in ("api_key", "base_url", "calibrate_model", "summary_model"):
        _require_non_empty(llm_section, field, f"llm.{field}")

    # Same "green preflight, boot-fatal real start" gap as the four hard keys
    # above, one level down: LLMConfig.from_dict (llm/core/config.py) also
    # does `float(llm_config.get("total_timeout", 300.0))` -- a non-numeric
    # value raises ValueError -- and immediately treats
    # segmentation/structured_calibration/speaker_inference/quality_validation
    # as dicts (`.get(...)` is called on each a few lines later in from_dict),
    # so a string/list/int there raises AttributeError. Both only surface the
    # first time a real lifespan constructs LLMConfig; absent keys are fine
    # (from_dict's own `.get(key, {})` / `.get(key, 300.0)` defaults apply),
    # only present-but-wrong-typed values are rejected here.
    if "async_calibration_backfill" in llm_section:
        logger.warning(
            "deprecated-async-calibration-backfill: llm.async_calibration_backfill "
            "has been removed and is ignored; remove it from the configuration"
        )
        llm_section.pop("async_calibration_backfill")
    if "total_timeout" in llm_section and (not isinstance((timeout := llm_section["total_timeout"]), (int, float)) or isinstance(timeout, bool)):
        raise ConfigError("llm.total_timeout must be a number")

    for nested_key in (
        "segmentation",
        "structured_calibration",
        "speaker_inference",
        "quality_validation",
    ):
        nested_section = llm_section.get(nested_key)
        if nested_section is not None and not isinstance(nested_section, dict):
            raise ConfigError(f"llm.{nested_key} must be an object")

    if "funasr" in config:
        raise ConfigError("funasr.server_url is not supported; use funasr_spk_server.server_url")

    # Credentials are strict only when the corresponding backend is explicitly
    # enabled. Disabled or absent optional backends do not block startup.
    backend_sections = {
        "tikhub": (
            "api_key",
            {"enabled", "api_key", "alternate_api_key", "max_retries", "retry_delay", "timeout"},
        ),
        "capswriter": (
            "server_url",
            {
                "enabled", "server_url", "max_retries", "retry_delay",
                "max_concurrency",
                "file_seg_duration", "file_seg_overlap",
                # 已删除的死键：仍列入 allowed，只为了给出迁移诊断而不是笼统的
                # "not a supported field"，具体见 _REMOVED_ASR_KEYS。
                "connection_timeout", "enable_hot_words",
            },
        ),
        "funasr_spk_server": (
            "server_url",
            {
                "enabled", "server_url", "auth_token", "max_retries", "retry_delay",
                "poll_interval", "poll_recv_timeout",
                "total_timeout", "first_delay_fallback", "send_terms",
                "connection_timeout",
            },
        ),
    }
    for section_name, (credential, allowed) in backend_sections.items():
        section = config.get(section_name)
        if section is not None and not isinstance(section, dict):
            raise ConfigError(f"{section_name} must be an object")
        if section:
            _reject_unknown(section, allowed, section_name)
        if section and "enabled" in section and not isinstance(section["enabled"], bool):
            raise ConfigError(f"{section_name}.enabled must be a boolean")
        if section and section.get("enabled") is True:
            _require_non_empty(section, credential, f"{section_name}.{credential}")
        if not section:
            continue
        for string_field in (credential, "alternate_api_key", "auth_token"):
            if string_field in section and not isinstance(section[string_field], str):
                raise ConfigError(f"{section_name}.{string_field} must be a string")
        for field in ("max_retries",):
            if field in section:
                value = section[field]
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise ConfigError(
                        f"{section_name}.{field} must be a non-negative integer"
                    )
        if section_name == "capswriter" and "max_concurrency" in section:
            value = section["max_concurrency"]
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigError(
                    f"{CAPSW_CONCURRENCY_INVALID}: capswriter.max_concurrency must be a positive integer"
                )
        for field in (
            "retry_delay",
            "timeout",
            "connection_timeout",
            "file_seg_duration",
            "file_seg_overlap",
            "poll_interval",
            "poll_recv_timeout",
            "total_timeout",
            "first_delay_fallback",
        ):
            if field in section:
                value = section[field]
                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or value < 0
                ):
                    raise ConfigError(
                        f"{section_name}.{field} must be a non-negative number"
                    )
        for field in ("enable_hot_words", "send_terms"):
            if field in section and not isinstance(section[field], bool):
                raise ConfigError(f"{section_name}.{field} must be a boolean")
        # 类型校验全跑完才处理已删除键：非法类型仍报具体字段，合法的旧配置
        # 拿到一条迁移诊断后被剔除（不会留在生效配置里继续骗人）。
        for removed_key in tuple(section):
            hint = _REMOVED_ASR_KEYS.get(removed_key)
            if hint is None:
                continue
            logger.warning(
                f"{ASR_CONFIG_KEY_REMOVED} key={section_name}.{removed_key} {hint}"
            )
            section.pop(removed_key)
        if "server_url" in section:
            # 启动期唯一解析（#430）：生效配置里从此只存规范化 URL，客户端与
            # 监控都直接用它，不再各自解释一遍。
            try:
                section["server_url"] = resolve_asr_endpoint(
                    section_name, section["server_url"]
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc

    _validate_bilibili_config(config)

    risk_control = config.get("risk_control")
    if risk_control is not None and not isinstance(risk_control, dict):
        raise ConfigError("risk_control must be an object")
    if risk_control and "enabled" in risk_control and not isinstance(
        risk_control["enabled"], bool
    ):
        raise ConfigError("risk_control.enabled must be a boolean")
    return config


def _validate_users_json(config: dict) -> None:
    """Validate the users.json a real boot will load, without creating a
    database, thread, or external connection.

    UserManager has no config-driven override for where users.json lives:
    every real construction site (RuntimeContext.start() below, and the
    legacy get_user_manager() singleton in utils/accounts/user_manager.py)
    calls UserManager(...) without a users_config_path, so it always
    resolves to the same hardcoded default (<project_root>/config/
    users.json). --check-config must therefore use that identical
    resolution rather than inventing a separate path lookup that could
    drift from it.

    UserManager.__init__ itself has no side effects beyond reading that one
    file and holding the parsed result in memory (a threading.Lock is
    created but never acquired/started as a real thread here, and no
    database or network connection is touched), so constructing it directly
    is safe to run during --check-config. A missing file is the one
    legacy-fallback case (single-token mode) and does not raise; an
    existing-but-invalid file (empty, malformed JSON, duplicate user_id,
    disallowed permission, ...) raises UserConfigError from
    UserManager._validate_users, which is re-raised here as a ConfigError so
    --check-config fails with a non-zero exit and a readable message instead
    of silently passing a config that will only blow up once a real
    lifespan calls RuntimeContext.start().
    """
    from ..utils.accounts.user_manager import UserConfigError, UserManager

    try:
        UserManager(fallback_config=config)
    except UserConfigError as exc:
        raise ConfigError(f"users configuration invalid: {exc}") from exc


def _rehearse_llm_config(config: dict) -> None:
    """演练真实启动会对 llm 段做的解析，堵住 validate_config 显式校验漏掉的
    深层字段（如 llm.quality_validation.quality_threshold 类型、
    llm.segmentation.quality_validation 类型等）。

    根治动机：validate_config 此前只逐个白名单式校验它认识的 llm 深层字段
    （见上方 total_timeout / 四个嵌套段的显式检查），每次 LLMConfig.from_dict
    新增一个隐式依赖 dict 形状的读取，就得同步在这里手工补一条校验，永远
    滞后一步。这里改为直接调用真实启动会调用的解析器本身
    （LLMConfig.from_dict + set_default_config 同款的 provider_patterns 校验），
    让"预检通过 ⇒ 真实解析不炸"从调用关系上成立，而不是靠人工逐键对齐维持。

    两者均为纯解析（无 IO/网络/线程/文件写，逐行读过 llm/core/config.py 与
    _normalize_provider_patterns 确认）：
    - LLMConfig.from_dict 只做 dict 取值与 dataclass 构造。
    - _normalize_provider_patterns 只做类型校验与 dict 浅拷贝，是
      set_default_config 中会产生副作用（构造全局 SyncLLMClient、写入
      llm-compat 全局 custom patterns 注册表）那部分之外的纯校验切片。

    现有 validate_config 的显式校验予以保留（面向常见错误给出更聚焦的
    字段名提示）；这里是兜底层，用于捕获显式校验暂未覆盖到的形状错误，
    并在 from_dict 未来新增硬键时自动跟上，无需再手工加白名单条目。
    """
    from ..llm.core.config import LLMConfig
    from ..llm.llm import _normalize_provider_patterns

    try:
        LLMConfig.from_dict(config)
        _normalize_provider_patterns(config.get("llm") or {})
    except Exception as exc:
        raise ConfigError(f"llm configuration cannot be parsed at startup: {exc}") from exc


def _rehearse_set_default_config_types(config: dict) -> None:
    """演练 set_default_config（llm/llm.py）在真实启动时对 llm 段剩余字段做的
    数值转换与构造参数校验，堵住 _rehearse_llm_config 覆盖不到的那一处。

    真实启动路径：api/app.py::startup_event() 无条件调用
    `set_default_config(config)`。该函数在 api_key/base_url 都非空时
    （validate_config 已保证这两者非空，故这个分支在通过校验的配置上总会
    触达）会执行：
        total_timeout = float(llm_cfg.get(
            "total_timeout", llm_cfg.get("timeout", DEFAULT_LLM_TIMEOUT)
        ))
    这条转换和 llm/core/config.py::LLMConfig.from_dict 里的 total_timeout
    转换是两套独立逻辑——from_dict 只读 "total_timeout" 键，这里在其基础上
    还多一层向后兼容的 "timeout" 键 fallback。validate_config 现有的
    llm.total_timeout 类型检查、以及 _rehearse_llm_config 对
    LLMConfig.from_dict 的演练，都覆盖不到"只填了 timeout、没填
    total_timeout"这种配置——这类配置此前能穿过 --check-config，只在真实
    启动调用 set_default_config 时才因 float() 转换失败而崩溃。

    同一函数接着会把 refusal_keywords_url/collector_url 等原始配置值直接
    传给 `SyncLLMClient(...)`（llm-compat 的 `BaseClient.__init__`，见
    .venv 下 `llm_compat/_base.py`），后者在**构造期**（不是等到真正发起
    一次 chat() 调用时）就立即消费这两个参数：
        if refusal_keywords_url:
            if isinstance(refusal_keywords_url, str):
                ...
            else:
                self._refusal_keywords_urls = list(refusal_keywords_url)
            for url in self._refusal_keywords_urls:
                get_cached_keywords(url)   # 真实网络请求
        if collector_url:
            self._collector = CollectorClient(url=collector_url, ...)
            # CollectorClient.__init__ 内部立即执行 url.rstrip("/")
    一个 truthy 但非字符串/不可迭代的 refusal_keywords_url（如误填的整数、
    布尔值）会让 `list(refusal_keywords_url)` 立即抛 TypeError；一个
    truthy 但非字符串的 collector_url 会让 CollectorClient 内的
    `url.rstrip("/")` 立即抛 AttributeError。两者都不会等到真实发起 LLM
    请求，而是在 set_default_config() 本身、也就是 app 启动的那一刻就炸——
    这类配置此前能穿过 --check-config（因为这里从未构造过 SyncLLMClient），
    只在真实启动时才崩溃，与 total_timeout 那处是同一类"预检绿灯、启动
    崩溃"缺口。

    max_retries/base_delay/max_delay/content_fallbacks 等其余构造参数经
    逐行核对 `BaseClient.__init__`：均只是原样赋值给实例属性，不在构造期
    做任何类型转换或方法调用——只有在真正发起一次 chat() 请求时才可能因
    类型不对而出错，那已经是运行时路径，不是"预检绿灯、启动即崩溃"的
    这类缺口，故不纳入这里。

    不调用 set_default_config 本身或构造 SyncLLMClient：前者会真的初始化
    全局 SyncLLMClient 单例并写入 llm-compat 的 custom patterns 注册表；
    后者的 __init__（llm_compat/sync.py）在配置了 refusal_keywords_url 时
    会通过 get_cached_keywords(url) 发起真实网络请求拉取远端关键词列表，
    是本函数明确不允许触发的副作用。这里只单独复现上面那一行数值转换 +
    对 refusal_keywords_url/collector_url 的结构校验，纯计算，无 IO。
    """
    from ..llm.llm import DEFAULT_LLM_TIMEOUT

    llm_cfg = config.get("llm") or {}
    api_key = llm_cfg.get("api_key", "")
    base_url = llm_cfg.get("base_url", "")
    if not api_key or not base_url:
        # set_default_config 本身在这种情况下提前 return，不会走到下面的数值
        # 转换。validate_config 已将 llm.api_key/base_url 列为必需字段，通过
        # 校验的配置不会落入这个分支；保留只是为了和真实函数的分支结构一致。
        return
    try:
        float(llm_cfg.get("total_timeout", llm_cfg.get("timeout", DEFAULT_LLM_TIMEOUT)))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"llm configuration cannot be parsed at startup: {exc}") from exc

    refusal_keywords_url = llm_cfg.get("refusal_keywords_url")
    if refusal_keywords_url is not None:
        if isinstance(refusal_keywords_url, str):
            pass
        elif isinstance(refusal_keywords_url, list):
            if not all(isinstance(item, str) for item in refusal_keywords_url):
                raise ConfigError(
                    "llm.refusal_keywords_url list items must all be strings"
                )
        else:
            raise ConfigError(
                "llm.refusal_keywords_url must be a string, a list of strings, or null"
            )

    collector_url = llm_cfg.get("collector_url")
    if collector_url is not None and not isinstance(collector_url, str):
        raise ConfigError("llm.collector_url must be a string or null")


def _rehearse_log_config(config: dict) -> None:
    """演练真实启动会对 log 段做的解析（RuntimeContext.__init__ ->
    utils/logging/logger.py::setup_logger(bootstrap=False)）。

    setup_logger 在生产模式下会真的创建 loguru sink 并写文件（副作用），
    --check-config 不能直接调用它本体。这里改为调用从 setup_logger 里抽出的
    纯解析函数 _parse_log_settings（无 IO），复现 log.level 是否为字符串
    且为合法级别名、log.file 是否为非空字符串、max_size/backup_count 是否
    为 loguru rotation/retention 能接受的 int/str 这几处类型约束——垃圾类型
    （如 log.level 传数字、log.file 传对象）此前只会在真实启动创建 sink 时
    才炸，--check-config 看不到。
    """
    from ..utils.logging.logger import _parse_log_settings

    try:
        _parse_log_settings(config)
    except Exception as exc:
        raise ConfigError(f"log configuration cannot be parsed at startup: {exc}") from exc


def _rehearse_notification_config(config: dict) -> None:
    """演练真实启动会对通知相关配置段做的解析（api/app.py::startup_event()
    无条件调用的 init_all_notifiers()，进而触达
    utils/notifications/channel.py::init_global_feishu_notifier() 与
    utils/notifications/router.py::NotificationRouter._init_channels_from_config()）。

    这两处都会执行 `config.get("wechat", {}).get(...)` /
    `config.get("feishu", {}).get(...)`——若 wechat/feishu 配置成非对象
    （字符串/数字等），`.get()` 会在真实启动时抛出未捕获的 AttributeError；
    init_all_notifiers() 在 app.py 里没有包 try/except，会直接中断 lifespan
    启动。--check-config 目前完全不读这两个配置段，看不到这类缺口。

    不直接调用这三个真实入口：它们各自都会触发真实的、有副作用的构造
    （WeComNotifier/FeishuNotifier 全局单例、NotificationRouter 内部按配置
    尝试真的构造 WeComChannel/FeishuChannel），且都通过裸调用
    `utils.logging.load_config()`（走模块级配置缓存/环境变量路径解析）读取
    配置，而不是复用这里传入的、已校验过的 config 字典——直接调用会绕开
    --check-config 指定的 --config 路径，读到另一份配置。这里只做与它们
    完全相同的"取值 + 当 dict 用 .get()"这一步，纯读取，无副作用、无网络。
    """
    for section_name in ("wechat", "feishu"):
        section = config.get(section_name, {})
        if not isinstance(section, dict):
            raise ConfigError(f"{section_name} must be an object")


def _rehearse_ytdlp_config(config: dict) -> None:
    """演练真实启动会对 ytdlp 段做的解析。

    validate_config 完全不读 ytdlp 段，但 app.py 启动时无条件构造
    `YtdlpConfigBuilder(config)` 并调用 `validate_cookie_on_startup()`
    （见 api/app.py 中 "Initializing yt-dlp configuration" 附近）——
    `ytdlp` 为非对象、或 `ytdlp.youtube_cookie` 为非对象时，`--check-config`
    此前会放行，真实启动才在 `.get(...)` 上炸出 AttributeError。这里直接
    调用与启动同一套构造 + 校验，堵住这类"预检绿灯、启动崩溃"的缺口。

    YtdlpConfigBuilder 的构造函数只保存引用，无副作用；
    validate_cookie_on_startup() 仅在 ytdlp.youtube_cookie.enabled 为真时
    才读取本地 cookie 文件（与真实启动完全一致的行为，不是本次校验新引入
    的副作用），不发起任何网络请求。
    """
    from ..utils.ytdlp import YtdlpConfigBuilder

    try:
        YtdlpConfigBuilder(config).validate_cookie_on_startup()
    except Exception as exc:
        raise ConfigError(f"ytdlp configuration cannot be parsed at startup: {exc}") from exc


def load_and_validate_config(config_path: str | os.PathLike | None = None) -> dict:
    """加载配置并在不产生副作用的前提下演练所有启动期解析器。

    演练覆盖（有界合同——新增一类启动期解析器时，先在这里补一条演练，再把
    它加进下面这份清单，供后续 review 直接对照，不必逐个 commit 翻找）：
        1. llm：LLMConfig.from_dict + set_default_config 的剩余数值转换
           （_rehearse_llm_config / _rehearse_set_default_config_types）
        2. ytdlp：YtdlpConfigBuilder 构造 + validate_cookie_on_startup
           （_rehearse_ytdlp_config）
        3. users.json：UserManager(fallback_config=...) 的严格校验
           （_validate_users_json）
        4. log：setup_logger 消费的 log 段类型校验（_rehearse_log_config）
        5. notification：init_all_notifiers() 消费的 wechat/feishu 段结构
           （_rehearse_notification_config）
    """
    try:
        config = load_config(config_path, use_cache=False)
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {exc.filename}") from exc
    except Exception as exc:
        raise ConfigError(f"failed to parse configuration: {exc}") from exc
    validated = validate_config(config)
    _validate_users_json(validated)
    _rehearse_llm_config(validated)
    _rehearse_set_default_config_types(validated)
    _rehearse_ytdlp_config(validated)
    _rehearse_log_config(validated)
    _rehearse_notification_config(validated)
    return validated
