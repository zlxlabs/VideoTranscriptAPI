#!/usr/bin/env python3
"""VideoTranscriptAPI CLI client — stdlib-only, cross-platform.

Subcommands:
  submit         Submit a transcription task for a video/podcast URL.
  status         Check the status of a task by task_id.
  wait           Poll with server-side long-polling until the task is done.
  result         Fetch the finished text (calibrated/summary/transcript) by view_token.
  history        Query past tasks with filters.
  search         Search transcript text and return snippets, not full bodies.
  filter-options List available filter values (platforms/authors/webhooks).
  profile        Show the current user profile.
  health         Probe the server health endpoint.

Env:
  VIDEO_TRANSCRIPT_API_BASE_URL  e.g. http://localhost:8000  (required for most ops)
  VIDEO_TRANSCRIPT_API_TOKEN     Bearer token                 (required for auth'd ops)

Exit codes:
  0 success
  1 business failure (task failed, not found, empty result)
  2 transport/infra (network, 5xx, auth 4xx)
  3 configuration (missing env, bad args)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
import time
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

DEFAULT_TIMEOUT = 30
RESULT_TYPES = ("calibrated", "summary", "transcript")
HISTORY_STATUSES = ("all", "success", "failed")
SEARCH_SCOPES = ("meta", "summary", "calibrated", "all")

# `wait` subcommand: server-side long polling (GET /api/task/{id}?wait=N).
# The client HTTP timeout must exceed the per-request wait slice.
WAIT_SLICE_SECONDS = 30
WAIT_HTTP_TIMEOUT = WAIT_SLICE_SECONDS + 10
DEFAULT_WAIT_TOTAL_TIMEOUT = 600


# ---------- Error classes ----------


class ConfigError(Exception):
    """Missing env var or bad CLI args — exit 3."""


class TransportError(Exception):
    """Network / 5xx / auth failure — exit 2."""


class BusinessError(Exception):
    """Valid response but logical failure (task failed, 404) — exit 1."""


# ---------- Env fallback ----------

_env_loaded = False


def _load_env_files() -> None:
    """从常见配置文件补全缺失的环境变量（不覆盖已有值）。

    按优先级依次尝试：
    1. ~/.hermes/.env          — Hermes 的标准 env 存储
    2. ~/.claude/settings.json — Claude Code 的 env 字段
    3. 脚本同级目录的 .env    — 本地开发用
    """
    global _env_loaded
    if _env_loaded:
        return
    _env_loaded = True

    home = os.path.expanduser("~")

    # .env 格式：KEY=VALUE（忽略注释和空行）
    for env_path in [
        os.path.join(home, ".hermes", ".env"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    ]:
        if os.path.isfile(env_path):
            try:
                with open(env_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if "=" not in line:
                            continue
                        key, _, value = line.partition("=")
                        key = key.strip()
                        value = value.strip().strip("'\"")
                        if key and key not in os.environ:
                            os.environ[key] = value
            except OSError:
                pass

    # Claude Code settings.json
    settings_path = os.path.join(home, ".claude", "settings.json")
    if os.path.isfile(settings_path):
        try:
            with open(settings_path, encoding="utf-8") as f:
                settings = json.loads(f.read())
            env_dict = settings.get("env")
            if isinstance(env_dict, dict):
                for key, value in env_dict.items():
                    if key not in os.environ and isinstance(value, str):
                        os.environ[key] = value
        except (OSError, json.JSONDecodeError):
            pass


# ---------- HTTP helpers ----------


def _require_env(name: str) -> str:
    _load_env_files()
    val = os.environ.get(name)
    if not val:
        raise ConfigError(
            f"环境变量 {name} 未设置。请在 Claude Code / Hermes / OpenClaw "
            f"的对应配置中设置（参见 SKILL.md 的 Env 部分）。"
        )
    return val


def _base_url() -> str:
    """API 调用用的地址。通常是内网/局域网/tailnet，优先保证低延迟。"""
    return _require_env("VIDEO_TRANSCRIPT_API_BASE_URL").rstrip("/")


def _public_url() -> str:
    """给用户看的地址。若设置了 PUBLIC_URL 就用它（公网可访问），否则 fallback 到 BASE_URL。

    场景：服务端实际跑在内网（如 tailnet / 局域网），但用户可能从公网打开 `/view/<token>` 页面。
    这时需要两个地址分离：API 请求走内网（快），给用户的链接用公网域名。
    """
    _load_env_files()
    pub = os.environ.get("VIDEO_TRANSCRIPT_API_PUBLIC_URL")
    if pub:
        return pub.rstrip("/")
    return _base_url()


def _auth_headers() -> dict[str, str]:
    token = _require_env("VIDEO_TRANSCRIPT_API_TOKEN")
    return {"Authorization": f"Bearer {token}"}


def _response_headers(resp_or_err: Any) -> Any:
    headers = getattr(resp_or_err, "headers", None)
    if headers is not None:
        return headers
    headers = getattr(resp_or_err, "hdrs", None)
    if headers is not None:
        return headers
    info_fn = getattr(resp_or_err, "info", None)
    if callable(info_fn):
        return info_fn()
    return None


def _get_header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        val = getter(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    target = name.lower()
    items_fn = getattr(headers, "items", None)
    if callable(items_fn):
        for k, v in items_fn():
            if str(k).lower() == target and isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _request(
    method: str,
    path: str,
    *,
    auth: bool = True,
    json_body: dict | None = None,
    query: dict | None = None,
    accept_text: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
    raise_on_5xx: bool = True,
) -> tuple[int, Any, Any]:
    """Send an HTTP request and return (status_code, parsed_body, headers).

    parsed_body is dict/list for JSON responses, str when accept_text=True.
    Raises TransportError on network failures, 401/403, and (by default) 5xx.
    """
    url = f"{_base_url()}{path}"
    if query:
        qs = {k: v for k, v in query.items() if v is not None and v != ""}
        if qs:
            url = f"{url}?{urlparse.urlencode(qs, doseq=True)}"

    headers = {"User-Agent": "videotranscript-skill/1.0"}
    if auth:
        headers.update(_auth_headers())
    if accept_text:
        headers["Accept"] = "text/plain, */*"
    else:
        headers["Accept"] = "application/json"

    data_bytes: bytes | None = None
    if json_body is not None:
        data_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urlrequest.Request(url=url, data=data_bytes, method=method, headers=headers)
    resp_headers: Any = None
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            raw = resp.read()
            resp_headers = _response_headers(resp)
    except urlerror.HTTPError as e:
        status = e.code
        raw = e.read() if e.fp else b""
        resp_headers = _response_headers(e)
    except urlerror.URLError as e:
        raise TransportError(f"网络错误: {e.reason}") from e
    except TimeoutError as e:
        raise TransportError(f"请求超时 ({timeout}s): {url}") from e

    # Classify
    if status in (401, 403):
        raise TransportError(
            f"认证失败 (HTTP {status})。检查 VIDEO_TRANSCRIPT_API_TOKEN 是否正确。"
        )
    if raise_on_5xx and status >= 500:
        snippet = raw[:500].decode("utf-8", errors="replace")
        raise TransportError(f"服务端错误 (HTTP {status}): {snippet}")

    if accept_text:
        return status, raw.decode("utf-8", errors="replace"), resp_headers

    if not raw:
        return status, None, resp_headers
    try:
        return status, json.loads(raw.decode("utf-8")), resp_headers
    except json.JSONDecodeError:
        # Fallback: return raw text for non-JSON bodies
        return status, raw.decode("utf-8", errors="replace"), resp_headers


# ---------- Output helpers ----------


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_markdown_kv(title: str, kv: dict[str, Any]) -> None:
    print(f"# {title}\n")
    for k, v in kv.items():
        if v is None or v == "":
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        print(f"- **{k}**: {v}")


# ---------- Commands ----------


def cmd_submit(args: argparse.Namespace) -> int:
    _load_env_files()
    body: dict[str, Any] = {"url": args.url}
    if args.speaker:
        body["use_speaker_recognition"] = True
    if args.no_notify:
        body["notify"] = "none"
    else:
        webhook = args.webhook or os.environ.get("VIDEO_TRANSCRIPT_API_WECHAT_WEBHOOK")
        if webhook:
            body["wechat_webhook"] = webhook
        feishu_webhook = args.feishu_webhook or os.environ.get("VIDEO_TRANSCRIPT_API_FEISHU_WEBHOOK")
        if feishu_webhook:
            body["feishu_webhook"] = feishu_webhook
    if args.download_url:
        body["download_url"] = args.download_url
    meta = {}
    if args.title:
        meta["title"] = args.title
    if args.author:
        meta["author"] = args.author
    if args.description:
        meta["description"] = args.description
    if meta:
        body["metadata_override"] = meta

    status, resp, _ = _request("POST", "/api/transcribe", json_body=body)

    if status == 400:
        raise BusinessError(f"请求参数有误: {resp}")
    if status == 404:
        raise BusinessError(f"资源不存在: {resp}")
    if status == 503:
        raise TransportError("任务队列已满，请稍后重试（HTTP 503）")
    if status not in (200, 202):
        raise TransportError(f"提交失败 HTTP {status}: {resp}")

    data = (resp or {}).get("data") or {}
    task_id = data.get("task_id")
    view_token = data.get("view_token")
    if not task_id:
        raise TransportError(f"响应缺少 task_id: {resp}")

    if args.format == "json":
        _emit_json(
            {
                "task_id": task_id,
                "view_token": view_token,
                "view_url": f"{_public_url()}/view/{view_token}" if view_token else None,
                "raw": resp,
            }
        )
    else:
        base = _public_url()
        view_url = f"{base}/view/{view_token}" if view_token else "(view_token 缺失)"
        print(
            textwrap.dedent(
                f"""\
            # 任务已提交

            - **预计耗时**: 5–15 分钟（取决于视频时长与队列）
            - **view_token**: `{view_token}`

            **查看链接（请单独发送给用户）**:
            [{view_url}]({view_url})

            后续调用 `result {view_token} --type summary` 查进度和拉总结。
            返回 202 = 还在处理，返回 200 = 完成。"""
            ).strip()
        )
    return 0


def _lookup_view_token_by_task_id(task_id: str) -> str | None:
    """反查 task_id 对应的 view_token。

    服务端的 `/api/task/{task_id}` 在成功时（尤其命中缓存）不带 view_token，
    agent 要拉结果必须要 view_token。这里扫一遍 `/api/audit/history` 的
    success 条目（limit=1000 覆盖最近几千条），按 task_id 精确匹配。

    出错/未找到时返回 None，由调用方兜底提示用户访问 web 页面。
    """
    try:
        status, resp, _ = _request(
            "GET",
            "/api/audit/history",
            query={"limit": 1000, "offset": 0, "status": "success"},
        )
        if status != 200 or not isinstance(resp, dict):
            return None
        data = resp.get("data") or {}
        items = data.get("items") if isinstance(data, dict) else None
        if not items:
            return None
        for it in items:
            if isinstance(it, dict) and it.get("task_id") == task_id:
                return it.get("view_token") or None
    except Exception:
        return None
    return None


def _task_status_from_response(resp: Any) -> str:
    """从任务查询响应推断任务状态。

    服务端 HTTP 层恒 200；业务码在 body.code（202=进行中、500=失败、
    其余=成功）。data.status 为显式字段，仅在缺失时按业务码兜底。
    """
    data = (resp or {}).get("data") or {}
    body_code = (resp or {}).get("code")
    if body_code == 202:
        return data.get("status") or "processing"
    if body_code == 500:
        return data.get("status") or "failed"
    return data.get("status") or "success"


def _fetch_task(task_id: str) -> tuple[int, Any]:
    """GET /api/task/{task_id}；404 转 BusinessError，其余非 200 转 TransportError。"""
    status, resp, _ = _request("GET", f"/api/task/{urlparse.quote(task_id)}")
    if status == 404:
        raise BusinessError(f"任务不存在: {task_id}")
    if status != 200:
        raise TransportError(f"查询失败 HTTP {status}: {resp}")
    return status, resp


def cmd_status(args: argparse.Namespace) -> int:
    status, resp = _fetch_task(args.task_id)
    return _render_status(args.task_id, status, resp, args.format)


def _render_status(
    task_id: str,
    http_status: int,
    resp: Any,
    fmt: str,
    timed_out: bool | None = None,
) -> int:
    """渲染任务状态响应（status 与 wait 共用的输出路径）。"""
    data = (resp or {}).get("data") or {}
    message = (resp or {}).get("message") or ""
    task_status = _task_status_from_response(resp)

    # success 但响应不含 view_token（常见于缓存命中）→ 反查 history 补齐。
    # 这样 agent 拿 task_id 就能闭环到 result，不必再找用户要 view_token。
    view_token = data.get("view_token")
    if task_status == "success" and not view_token:
        view_token = _lookup_view_token_by_task_id(task_id)

    if fmt == "json":
        payload: dict[str, Any] = {
            "http_status": http_status,
            "task_status": task_status,
            "view_token": view_token,
            "data": data,
            "raw": resp,
        }
        if timed_out is not None:
            payload["timed_out"] = timed_out
        _emit_json(payload)
        return 1 if task_status == "failed" else 0

    # markdown
    kv: dict[str, Any] = {
        "task_status": task_status,
        "message": message or data.get("message"),
        "view_token": view_token,
        "title": data.get("title"),
        "author": data.get("author"),
        "platform": data.get("platform"),
    }
    if task_status in ("success", "failed"):
        kv["completed_at"] = data.get("completed_at")
    if task_status == "failed":
        kv["error"] = data.get("error") or message
    if task_status in ("queued", "processing", "calibrating"):
        kv["progress"] = data.get("progress")
    _emit_markdown_kv(f"任务状态: {task_status}", kv)

    if task_status == "success":
        if view_token:
            vurl = f"{_public_url()}/view/{view_token}"
            print(
                f"\n结果已就绪 —— `result {view_token} --type summary` "
                f"或访问 [{vurl}]({vurl})"
            )
        else:
            print(
                "\n结果已就绪，但没能反查到 view_token（可能任务过旧，已不在最近 1000 条历史里）。"
                f" 请使用 submit 时保存的 view_token 调 `result`，或直接访问 {_public_url()}/view/<view_token>。"
            )
    return 1 if task_status == "failed" else 0


def cmd_wait(args: argparse.Namespace) -> int:
    """长轮询等任务结束：循环调 GET /api/task/{id}?wait=30，直到终态或总超时。"""
    if args.timeout <= 0:
        raise ConfigError(f"--timeout 必须是正整数秒，得到 {args.timeout}")

    deadline = time.monotonic() + args.timeout
    timed_out = True
    last_status: int | None = None
    last_resp: Any = None

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        slice_wait = max(1, min(WAIT_SLICE_SECONDS, int(remaining)))
        status, resp, _ = _request(
            "GET",
            f"/api/task/{urlparse.quote(args.task_id)}",
            query={"wait": slice_wait},
            timeout=WAIT_HTTP_TIMEOUT,
        )
        if status == 404:
            raise BusinessError(f"任务不存在: {args.task_id}")
        if status != 200:
            raise TransportError(f"查询失败 HTTP {status}: {resp}")
        last_status, last_resp = status, resp
        if _task_status_from_response(resp) in ("success", "failed"):
            timed_out = False
            break

    exit_code = _render_status(
        args.task_id, last_status or 200, last_resp, args.format, timed_out=timed_out
    )
    # 总超时仍未终态 = 没等到，按业务失败退出（终态 failed 时 exit_code 已是 1）。
    return 1 if timed_out else exit_code


def cmd_result(args: argparse.Namespace) -> int:
    if args.type not in RESULT_TYPES:
        raise ConfigError(f"--type 必须是 {RESULT_TYPES} 之一，得到 {args.type!r}")

    path = f"/view/{urlparse.quote(args.view_token)}"
    status, text, headers = _request(
        "GET",
        path,
        auth=False,
        query={"raw": args.type},
        accept_text=True,
        raise_on_5xx=False,
    )
    error_code = _get_header(headers, "X-VTA-Error-Code")

    if status == 404:
        if error_code == "notes_not_generated":
            raise BusinessError(
                f"详细笔记尚未生成 (view_token={args.view_token}, type={args.type})"
            )
        if error_code == "cache_missing":
            raise BusinessError(
                f"任务缓存不存在或已被清理 (view_token={args.view_token}, type={args.type})"
            )
        if error_code == "artifact_missing":
            raise BusinessError(
                f"结果产物不存在 (type={args.type})。该任务可能未生成此类型内容。"
            )
        if error_code == "view_token_not_found":
            raise BusinessError(f"view_token 无效或已过期: {args.view_token}")
        raise BusinessError(f"未找到结果或 view_token 无效: {args.view_token}")
    if status == 410:
        raise BusinessError("结果已被清理 (HTTP 410)。原始文件已从服务器删除。")
    if status == 400:
        snippet = text[:300] if isinstance(text, str) else text
        raise BusinessError(f"请求或任务状态异常 (HTTP 400): {snippet}")
    if status == 500 and error_code == "task_failed":
        snippet = text[:300] if isinstance(text, str) else text
        raise BusinessError(
            f"任务处理失败，无可用结果 (view_token={args.view_token}): {snippet}"
        )
    if status >= 500:
        snippet = text[:500] if isinstance(text, str) else str(text)
        raise TransportError(f"服务端错误 (HTTP {status}): {snippet}")
    if status == 202:
        # Still processing — surface to caller with exit 0 and a hint
        if args.format == "json":
            _emit_json({"ready": False, "http_status": 202, "text": text})
        else:
            print("任务仍在处理中 (HTTP 202)。稍后再拉一次。")
        return 0
    if status != 200:
        raise TransportError(f"获取结果失败 HTTP {status}: {text[:300] if isinstance(text, str) else text}")

    if not text or (isinstance(text, str) and not text.strip()):
        raise BusinessError(f"结果为空 (type={args.type})。可能是该类型未生成。")

    if args.format == "json":
        _emit_json({"ready": True, "type": args.type, "text": text})
    else:
        print(text)
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    if args.status is not None and args.status not in HISTORY_STATUSES:
        raise ConfigError(
            f"--status 仅支持 {'/'.join(HISTORY_STATUSES)}（终态历史不支持 processing），得到 {args.status!r}"
        )
    query = {
        "start_date": args.start,
        "end_date": args.end,
        "webhook": args.webhook,
        "platform": args.platform,
        "author": args.author,
        "q": args.q,
        "status": args.status,
        "limit": args.limit,
        "offset": args.offset,
    }
    http_status, resp, _ = _request("GET", "/api/audit/history", query=query)

    if http_status != 200:
        raise TransportError(f"历史查询失败 HTTP {http_status}: {resp}")

    data = (resp or {}).get("data") or {}
    items = data.get("items") if isinstance(data, dict) else None
    if items is None:
        items = []
    total = data.get("total") if isinstance(data, dict) else None

    if args.format == "json":
        _emit_json(resp)
        return 0

    header = f"# 历史任务 ({len(items)} 条"
    if total is not None:
        header += f" / 共 {total}"
    header += ")"
    print(header)
    if not items:
        print("\n_（无匹配记录）_")
        return 0
    for it in items:
        if not isinstance(it, dict):
            continue
        title = it.get("title") or "(无标题)"
        platform = it.get("platform") or "?"
        author = it.get("author") or ""
        when = it.get("request_time") or ""
        status_val = it.get("status") or ""
        vt = it.get("view_token") or ""
        print(f"\n## {title}")
        bits = [f"平台: {platform}"]
        if author:
            bits.append(f"作者: {author}")
        if status_val:
            bits.append(f"状态: {status_val}")
        print("- " + "  ".join(bits))
        if when:
            print(f"- 时间: {when}")
        if vt:
            url = f"{_public_url()}/view/{vt}"
            print(f"- 查看: [{url}]({url})")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    query_text = (args.q or "").strip()
    if not query_text:
        raise ConfigError("搜索词 q 不能为空白 (blank query)")
    if args.scope not in SEARCH_SCOPES:
        raise ConfigError(
            f"--scope must be one of {'/'.join(SEARCH_SCOPES)}, got {args.scope!r}"
        )
    if args.limit < 1 or args.limit > 100:
        raise ConfigError(f"--limit must be between 1 and 100, got {args.limit}")
    if args.offset < 0:
        raise ConfigError(f"--offset must be >= 0, got {args.offset}")

    # POST body keeps the search term out of access logs.
    payload: dict[str, Any] = {
        "q": query_text,
        "scope": args.scope,
        "limit": args.limit,
        "offset": args.offset,
    }
    if args.platform:
        payload["platform"] = args.platform
    if args.author:
        payload["author"] = args.author
    if args.start:
        payload["start_date"] = args.start
    if args.end:
        payload["end_date"] = args.end
    http_status, resp, _ = _request("POST", "/api/search", json_body=payload)
    if http_status in (400, 422):
        raise BusinessError(f"搜索请求被拒绝 HTTP {http_status}: {resp}")
    if http_status != 200:
        raise TransportError(f"搜索失败 HTTP {http_status}: {resp}")
    data = (resp or {}).get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict):
        raise TransportError(f"搜索响应缺少 data: {resp}")
    if args.format == "json":
        _emit_json(resp)
        return 0
    _emit_search_markdown(data)
    return 0


def _emit_search_markdown(data: dict[str, Any]) -> None:
    items = data.get("items") if isinstance(data.get("items"), list) else []
    total = data.get("total")
    coverage = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
    header = f"# 搜索结果 ({len(items)} 条"
    if isinstance(total, int):
        header += f" / 命中 {total}"
    print(header + ")")
    scope = coverage.get("scope")
    scanned = coverage.get("scanned_tasks")
    candidates = coverage.get("total_candidates")
    if scope:
        print(f"\n- **范围**: {scope}")
    if scanned is not None and candidates is not None:
        print(f"- **覆盖**: 扫描 {scanned} / 候选 {candidates}")
    if coverage.get("truncated"):
        print("- **截断**: 仅扫描最新候选任务，更早的记录未检索")
    unreadable = coverage.get("unreadable_tasks") or 0
    if unreadable:
        print(f"- **不可读**: {unreadable} 条任务缓存无法读取")
    missing = coverage.get("missing_content_tasks") or 0
    if missing:
        print(f"- **缺失**: {missing} 条任务正文缺失或已过期")
    if not items:
        print("\n_（无匹配记录）_")
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get("title") or "(无标题)"
        platform = item.get("platform") or "?"
        author = item.get("author") or ""
        when = item.get("request_time_display") or ""
        matched = item.get("matched_in") or []
        if isinstance(matched, list):
            matched_text = ", ".join(str(field) for field in matched)
        else:
            matched_text = str(matched)
        snippet = item.get("snippet") or ""
        view_token = item.get("view_token") or ""
        print(f"\n## {title}")
        bits = [f"平台: {platform}"]
        if author:
            bits.append(f"作者: {author}")
        if when:
            bits.append(f"时间: {when}")
        print("- " + "  ".join(bits))
        if matched_text:
            print(f"- 命中: {matched_text}")
        if snippet:
            print(f"- 片段: {snippet}")
        if view_token:
            url = f"{_public_url()}/view/{view_token}"
            print(f"- 查看: [{url}]({url})")
            print(f"- 拉取: `result {view_token} --type summary|calibrated`")


def cmd_filter_options(args: argparse.Namespace) -> int:
    status, resp, _ = _request("GET", "/api/audit/filter-options")
    if status != 200:
        raise TransportError(f"获取过滤选项失败 HTTP {status}: {resp}")
    if args.format == "json":
        _emit_json(resp)
    else:
        data = (resp or {}).get("data") or resp or {}
        _emit_markdown_kv("过滤选项", data if isinstance(data, dict) else {"items": data})
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    status, resp, _ = _request("GET", "/api/users/profile")
    if status != 200:
        raise TransportError(f"获取 profile 失败 HTTP {status}: {resp}")
    if args.format == "json":
        _emit_json(resp)
    else:
        data = (resp or {}).get("data") or resp or {}
        _emit_markdown_kv("当前用户", data if isinstance(data, dict) else {"raw": data})
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    status, resp, _ = _request("GET", "/health", auth=False)
    if args.format == "json":
        _emit_json({"http_status": status, "body": resp})
    else:
        _emit_markdown_kv(
            f"Health (HTTP {status})",
            resp if isinstance(resp, dict) else {"body": resp},
        )
    return 0 if status == 200 else 1


# ---------- argparse wiring ----------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="videotranscript",
        description="VideoTranscriptAPI client for agents.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_format(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--format",
            choices=("markdown", "json"),
            default="markdown",
            help="输出格式，默认 markdown。JSON 适合程序消费。",
        )

    # submit
    sp = sub.add_parser("submit", help="提交转录任务")
    sp.add_argument("url", help="视频/播客 URL（YouTube/B站/抖音/小红书/小宇宙等）")
    sp.add_argument("--speaker", action="store_true", help="启用说话人识别（用 FunASR 引擎）")
    sp.add_argument("--webhook", help="企业微信 webhook URL（完成后推送）")
    sp.add_argument("--feishu-webhook", help="飞书 webhook URL（完成后推送）")
    sp.add_argument("--no-notify", action="store_true", help="本任务不发送任何 IM 通知")
    sp.add_argument("--download-url", help="直链下载 URL，绕过平台解析")
    sp.add_argument("--title", help="覆盖自动解析的标题（最多 200 字）")
    sp.add_argument("--author", help="覆盖自动解析的作者（最多 200 字）")
    sp.add_argument("--description", help="覆盖自动解析的简介（最多 2000 字）")
    add_format(sp)
    sp.set_defaults(func=cmd_submit)

    # status
    sp = sub.add_parser("status", help="查询任务状态")
    sp.add_argument("task_id")
    add_format(sp)
    sp.set_defaults(func=cmd_status)

    # wait
    sp = sub.add_parser(
        "wait",
        help="长轮询等任务结束（服务端挂起，不必频繁轮询）",
        description="循环调用 GET /api/task/{id}?wait=N，任务进终态或总超时即返回；"
        "输出与 status 一致。exit 0=成功，1=失败或超时。",
    )
    sp.add_argument("task_id")
    sp.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_WAIT_TOTAL_TIMEOUT,
        help=f"总超时秒数（默认 {DEFAULT_WAIT_TOTAL_TIMEOUT}）；到点返回当前状态",
    )
    add_format(sp)
    sp.set_defaults(func=cmd_wait)

    # result
    sp = sub.add_parser("result", help="拉取已完成任务的文字结果")
    sp.add_argument("view_token")
    sp.add_argument(
        "--type",
        choices=RESULT_TYPES,
        default="summary",
        help="结果类型：summary(总结,默认) / calibrated(校对后全文) / transcript(原始转录)",
    )
    add_format(sp)
    sp.set_defaults(func=cmd_result)

    # history
    sp = sub.add_parser("history", help="查询历史任务")
    sp.add_argument("--platform", help="平台过滤（youtube/bilibili/...）")
    sp.add_argument("--author", help="作者/频道过滤（可多值，用逗号分隔）")
    sp.add_argument("--status", help="状态过滤（all/success/failed，默认 success）")
    sp.add_argument("--webhook", help="webhook URL 过滤")
    sp.add_argument("--q", help="关键词搜索（标题/作者/内容）")
    sp.add_argument("--start", help="起始日期 YYYY-MM-DD")
    sp.add_argument("--end", help="结束日期 YYYY-MM-DD")
    sp.add_argument("--limit", type=int, default=20, help="每页条数（默认 20，上限 10000）")
    sp.add_argument("--offset", type=int, default=0, help="偏移（分页用）")
    add_format(sp)
    sp.set_defaults(func=cmd_history)

    # search
    sp = sub.add_parser("search", help="搜索历史正文，只返回片段指针")
    sp.add_argument("q", help="搜索词（支持中文短词，不区分大小写）")
    sp.add_argument(
        "--scope",
        default="all",
        help="搜索范围：meta/summary/calibrated/all，默认 all",
    )
    sp.add_argument("--platform", help="平台精确过滤（youtube/bilibili/...)")
    sp.add_argument("--author", help="作者/频道过滤（可多值，用逗号分隔）")
    sp.add_argument("--start", help="起始日期 YYYY-MM-DD")
    sp.add_argument("--end", help="结束日期 YYYY-MM-DD")
    sp.add_argument("--limit", type=int, default=20, help="每页条数（默认 20，上限 100）")
    sp.add_argument("--offset", type=int, default=0, help="偏移（分页用）")
    add_format(sp)
    sp.set_defaults(func=cmd_search)

    # filter-options
    sp = sub.add_parser("filter-options", help="获取可用的过滤选项（平台/作者/webhook 列表）")
    add_format(sp)
    sp.set_defaults(func=cmd_filter_options)

    # profile
    sp = sub.add_parser("profile", help="查询当前 token 对应的用户信息")
    add_format(sp)
    sp.set_defaults(func=cmd_profile)

    # health
    sp = sub.add_parser("health", help="服务健康检查（无需 token）")
    add_format(sp)
    sp.set_defaults(func=cmd_health)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"[config] {e}", file=sys.stderr)
        return 3
    except TransportError as e:
        print(f"[transport] {e}", file=sys.stderr)
        return 2
    except BusinessError as e:
        print(f"[business] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[interrupted]", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
