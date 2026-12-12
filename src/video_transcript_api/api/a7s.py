"""A7s analytics integration: same-origin proxy routes and AI crawler reporting."""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

from .context import get_logger

A7S_SCRIPT_URL = "https://a7s.ai/js/a7s.js"
A7S_EVENT_URL = "https://a7s.ai/api/event"
A7S_COLLECT_URL = "https://a7s.ai/api/collect"

A7S_PROXY_TIMEOUT_SECONDS = 5.0
A7S_SCRIPT_CACHE_TTL_SECONDS = 3600.0
A7S_SCRIPT_FAILURE_COOLDOWN_SECONDS = 30.0
A7S_EVENT_MAX_BODY_BYTES = 64 * 1024
A7S_SCRIPT_MAX_BODY_BYTES = 256 * 1024
A7S_EVENT_MAX_RESPONSE_BYTES = 64 * 1024
A7S_EVENT_MAX_CONCURRENCY = 32
A7S_MAX_INFLIGHT_COLLECT_TASKS = 64
A7S_SCRIPT_DEGRADED_BODY = "/* a7s unavailable */\n"

_AUTOMATED_UA_RE = re.compile(
    r"bot|crawl|spider|slurp|scrap|fetch|preview|headless|python|curl|wget|"
    r"http-?client|okhttp|axios|undici|go-http|java/|ChatGPT|OpenAI|Claude|"
    r"Anthropic|Perplexity|GoogleOther|Bytespider|meta-external|Mistral|"
    r"cohere|DeepSeek",
    re.IGNORECASE,
)

_STATIC_ASSET_EXTENSIONS = (
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".mp4",
    ".webm",
)

_SKIPPED_EXACT_PATHS = frozenset({"/js/a7s.js", "/api/event"})

# Strong references for fire-and-forget collect tasks so GC cannot drop them
# before completion.
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def get_a7s_site_key() -> str:
    site_key = os.environ.get("A7S_SITE_KEY", "").strip()
    if site_key and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", site_key):
        get_logger().warning("A7S-SITE-KEY-INVALID")
        return ""
    return site_key


def render_a7s_head_snippet(site_key: str | None = None) -> str:
    if site_key is None:
        site_key = get_a7s_site_key()
    if not site_key or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", site_key):
        return ""
    return (
        '<script>window.a7s=window.a7s||function(){(window.a7s.q=window.a7s.q||[]).push(arguments)};</script>\n'
        f'<script defer data-site="{site_key}" data-api="/api/event" '
        'data-scroll-depth data-outbound-links data-file-downloads '
        'data-form-submissions data-hash-routing src="/js/a7s.js"></script>'
    )


def inject_a7s_head(html: str, site_key: str | None = None) -> str:
    snippet = render_a7s_head_snippet(site_key)
    if not snippet:
        return html
    match = re.search(r"</head>", html, flags=re.IGNORECASE)
    if match is None:
        return html
    return html[:match.start()] + snippet + "\n" + html[match.start():]


def is_automated_user_agent(ua: str) -> bool:
    """Return True if the User-Agent matches A7s automated/AI crawler patterns."""
    if not ua:
        return False
    return bool(_AUTOMATED_UA_RE.search(ua))


def is_static_asset_path(path: str) -> bool:
    """Return True if the request path should be excluded from crawler reporting."""
    clean_path = path.split("?", 1)[0]
    if clean_path in _SKIPPED_EXACT_PATHS:
        return True
    if clean_path.startswith("/static/"):
        return True
    return clean_path.lower().endswith(_STATIC_ASSET_EXTENSIONS)


def _extract_client_ip(request: Request) -> str:
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first_ip = xff.split(",", 1)[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return ""


def _build_full_url(request: Request) -> str:
    raw_proto = request.headers.get("x-forwarded-proto", "")
    proto = raw_proto.split(",", 1)[0].strip().lower() if raw_proto else ""
    if proto not in ("http", "https"):
        proto = ""
    host = request.headers.get("host", "").strip()
    if proto or host:
        scheme = proto or request.url.scheme or "http"
        netloc = host or request.url.netloc
        return str(request.url.replace(scheme=scheme, netloc=netloc))
    return str(request.url)


def _is_valid_signature_agent(value: str) -> bool:
    return bool(
        value
        and len(value) <= 256
        and all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in value)
    )


def _resolve_logger(request: Request | None = None) -> Any:
    if request is not None:
        runtime = getattr(request.app.state, "runtime", None)
        runtime_logger = getattr(runtime, "logger", None)
        if runtime_logger is not None:
            return runtime_logger
    return get_logger()


async def _read_bounded_response(response: httpx.Response, max_bytes: int) -> bytes | None:
    if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
        return None
    try:
        content_length = int(response.headers.get("content-length", ""))
    except ValueError:
        content_length = 0
    if content_length > max_bytes:
        return None
    body = bytearray()
    async for chunk in response.aiter_raw(chunk_size=16384):
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    return bytes(body)


async def _send_collect_event(
    secret_key: str,
    payload: dict[str, Any],
    req_logger: Any,
) -> None:
    async def send() -> int:
        async with httpx.AsyncClient(timeout=A7S_PROXY_TIMEOUT_SECONDS) as client:
            async with client.stream(
                "POST", A7S_COLLECT_URL,
                json=payload,
                headers={
                    "Authorization": f"Bearer {secret_key}",
                    "Content-Type": "application/json",
                },
            ) as upstream:
                return upstream.status_code

    try:
        status_code = await asyncio.wait_for(send(), timeout=A7S_PROXY_TIMEOUT_SECONDS)
        if not 200 <= status_code < 300:
            req_logger.warning(
                f"A7S-COLLECT-FAILED: upstream status={status_code}"
            )
    except Exception as exc:
        req_logger.warning(f"A7S-COLLECT-FAILED: {type(exc).__name__}")


def register_a7s(app: FastAPI) -> None:
    """Register A7s same-origin proxy routes and AI crawler reporting middleware."""
    script_cache: dict[str, Any] = {"body": None, "expires_at": 0.0, "degraded_until": 0.0}
    script_lock = asyncio.Lock()
    event_inflight = 0

    @app.get("/js/a7s.js", include_in_schema=False)
    async def proxy_a7s_script(request: Request) -> Response:
        if not get_a7s_site_key():
            return Response(status_code=404)
        now = time.monotonic()
        cached_body = script_cache["body"]
        if cached_body is not None and now < script_cache["expires_at"]:
            return Response(
                content=cached_body,
                status_code=200,
                media_type="application/javascript",
                headers={
                    "Cache-Control": f"public, max-age={int(A7S_SCRIPT_CACHE_TTL_SECONDS)}"
                },
            )
        if now < script_cache["degraded_until"]:
            return Response(
                content=A7S_SCRIPT_DEGRADED_BODY,
                media_type="application/javascript",
                headers={"Cache-Control": "no-store"},
            )

        req_logger = _resolve_logger(request)
        async with script_lock:
            now = time.monotonic()
            cached_body = script_cache["body"]
            if cached_body is not None and now < script_cache["expires_at"]:
                return Response(
                    content=cached_body,
                    status_code=200,
                    media_type="application/javascript",
                    headers={
                        "Cache-Control": f"public, max-age={int(A7S_SCRIPT_CACHE_TTL_SECONDS)}"
                    },
                )
            if now < script_cache["degraded_until"]:
                return Response(
                    content=A7S_SCRIPT_DEGRADED_BODY,
                    media_type="application/javascript",
                    headers={"Cache-Control": "no-store"},
                )

            async def fetch_script() -> tuple[int, bytes | None]:
                async with httpx.AsyncClient(
                    timeout=A7S_PROXY_TIMEOUT_SECONDS,
                    follow_redirects=True,
                ) as client:
                    async with client.stream(
                        "GET", A7S_SCRIPT_URL, headers={"Accept-Encoding": "identity"}
                    ) as upstream:
                        body = await _read_bounded_response(upstream, A7S_SCRIPT_MAX_BODY_BYTES)
                        return upstream.status_code, body

            try:
                status_code, upstream_body = await asyncio.wait_for(
                    fetch_script(), timeout=A7S_PROXY_TIMEOUT_SECONDS
                )
                if status_code == 200 and upstream_body:
                    script_cache["body"] = upstream_body
                    script_cache["expires_at"] = (
                        time.monotonic() + A7S_SCRIPT_CACHE_TTL_SECONDS
                    )
                    return Response(
                        content=upstream_body,
                        status_code=200,
                        media_type="application/javascript",
                        headers={
                            "Cache-Control": f"public, max-age={int(A7S_SCRIPT_CACHE_TTL_SECONDS)}"
                        },
                    )
                req_logger.warning(
                    "A7S-SCRIPT-PROXY-DEGRADED: upstream status="
                    f"{status_code} length={len(upstream_body) if upstream_body is not None else 'over-limit'}"
                )
            except Exception as exc:
                req_logger.warning(
                    f"A7S-SCRIPT-PROXY-DEGRADED: {type(exc).__name__}"
                )

            script_cache["degraded_until"] = time.monotonic() + A7S_SCRIPT_FAILURE_COOLDOWN_SECONDS
            return Response(
                content=A7S_SCRIPT_DEGRADED_BODY,
                status_code=200,
                media_type="application/javascript",
                headers={"Cache-Control": "no-store"},
            )

    @app.post("/api/event", include_in_schema=False)
    async def proxy_a7s_event(request: Request) -> Response:
        nonlocal event_inflight
        if not get_a7s_site_key():
            return Response(status_code=404)
        if event_inflight >= A7S_EVENT_MAX_CONCURRENCY:
            _resolve_logger(request).warning("A7S-EVENT-PROXY-DROPPED")
            return Response(status_code=204)
        event_inflight += 1
        try:
            content_length = request.headers.get("content-length", "")
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = 0
            if declared_length > A7S_EVENT_MAX_BODY_BYTES:
                return Response(status_code=413)
            async def _read_event_body() -> bytes | None:
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > A7S_EVENT_MAX_BODY_BYTES:
                        return None
                    body.extend(chunk)
                return bytes(body)

            try:
                body = await asyncio.wait_for(
                    _read_event_body(), timeout=A7S_PROXY_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                _resolve_logger(request).warning("A7S-EVENT-BODY-TIMEOUT")
                return Response(status_code=408)
            if body is None:
                return Response(status_code=413)
            forward_headers: dict[str, str] = {"Accept-Encoding": "identity"}
            user_agent = request.headers.get("user-agent")
            if user_agent:
                forward_headers["User-Agent"] = user_agent
            content_type = request.headers.get("content-type")
            if content_type:
                forward_headers["Content-Type"] = content_type
            xff = (
                request.headers.get("x-forwarded-for")
                or request.headers.get("cf-connecting-ip")
                or (request.client.host if request.client and request.client.host else "")
            )
            if xff:
                forward_headers["X-Forwarded-For"] = xff

            async def forward_event() -> tuple[int, str | None, bytes | None]:
                async with httpx.AsyncClient(timeout=A7S_PROXY_TIMEOUT_SECONDS) as client:
                    async with client.stream(
                        "POST", A7S_EVENT_URL, content=body, headers=forward_headers
                    ) as upstream:
                        response_body = await _read_bounded_response(
                            upstream, A7S_EVENT_MAX_RESPONSE_BYTES
                        )
                        return upstream.status_code, upstream.headers.get("content-type"), response_body

            try:
                status_code, media_type, response_body = await asyncio.wait_for(
                    forward_event(), timeout=A7S_PROXY_TIMEOUT_SECONDS
                )
            except Exception as exc:
                _resolve_logger(request).warning(
                    f"A7S-EVENT-PROXY-FAILED: {type(exc).__name__}"
                )
                return Response(status_code=204)

            if response_body is None:
                _resolve_logger(request).warning("A7S-EVENT-PROXY-FAILED: response too large")
                return Response(status_code=204)
            if status_code == 204:
                return Response(status_code=204)
            return Response(
                content=response_body,
                status_code=status_code,
                media_type=media_type,
            )
        finally:
            event_inflight -= 1

    @app.middleware("http")
    async def report_a7s_ai_crawler(request: Request, call_next):
        response = await call_next(request)
        secret_key = os.environ.get("A7S_SECRET_KEY", "").strip()
        if not secret_key:
            return response

        path = request.url.path
        user_agent = request.headers.get("user-agent", "")
        if is_static_asset_path(path) or not is_automated_user_agent(user_agent):
            return response
        if len(_BACKGROUND_TASKS) >= A7S_MAX_INFLIGHT_COLLECT_TASKS:
            _resolve_logger(request).warning("A7S-COLLECT-DROPPED")
            return response

        event: dict[str, Any] = {
            "t": int(time.time()),
            "u": _build_full_url(request),
            "ua": user_agent,
            "ip": _extract_client_ip(request),
            "r": request.headers.get("referer", ""),
            "st": response.status_code,
        }
        raw_sig_agent = request.headers.get("signature-agent")
        if raw_sig_agent is not None:
            sig_agent = raw_sig_agent.strip(" ")
            if _is_valid_signature_agent(sig_agent):
                event["sa"] = sig_agent

        task = asyncio.create_task(
            _send_collect_event(
                secret_key,
                {"events": [event]},
                _resolve_logger(request),
            )
        )
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
        return response
