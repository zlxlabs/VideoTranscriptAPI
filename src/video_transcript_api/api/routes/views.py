import asyncio
from html import unescape
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ..a7s import inject_a7s_head, render_a7s_head_snippet
from ..context import (
    get_cache_manager,
    get_config,
    get_deep_read_prompt_presets,
    get_logger,
    lazy_resource,
    get_static_dir,
    get_templates,
)
from ..services.view_token_resolver import ViewTokenResolver
from ...errors import StorageReadError
from ...utils.rendering import (
    get_base_url,
    render_calibrated_content_smart,
    render_markdown_to_html,
    render_transcript_content,
)
from ...utils.rendering.og_card import (
    CARD_FILENAME,
    DEFAULT_FONT_BOLD_PATH,
    DEFAULT_FONT_PATH,
    load_share_card,
    png_filename,
    render_og_card,
)
from ...i18n import (
    get_ui_language,
    resolve_requested_language,
    t,
    ui_language_scope,
)
from ...utils.rendering.home_page import render_home_html
from ...utils.rendering.share_overview import resolve_share_overview
from ...utils.rendering.i18n_jinja import install_i18n
from ...utils.rendering.source_link_renderer import render_source_link_html
from ...utils.timeutil import format_datetime_for_display
from ...utils.llm_status import (
    CalibrationStatus,
    ChaptersStatus,
    NotesStatus,
    derive_calibration_status_from_stats,
)

logger = lazy_resource(get_logger)
cache_manager = lazy_resource(get_cache_manager)
templates = get_templates()
install_i18n(templates.env)
templates.env.globals["a7s_head_snippet"] = render_a7s_head_snippet

# View pages keep scripts and styles on this origin. Remote images and
# objects stay off; inline style and the theme bootstrap script are local.
VIEW_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _with_view_csp(response: Response) -> Response:
    """Attach the view-page Content-Security-Policy without replacing other headers."""
    response.headers["Content-Security-Policy"] = VIEW_CONTENT_SECURITY_POLICY
    return response
static_dir = get_static_dir()


router = APIRouter()

# View-page payloads that already have usable cache text. interrupted is not
# success (the task row stayed failed) but export/render treat the files the
# same way because they are on disk.
_CONTENT_VIEW_STATUSES = ("success", "interrupted")

# 平台代号 -> 展示名（下载文件名与 OG 卡片共用）
_PLATFORM_DISPLAY_MAP = {
    "youtube": "YouTube",
    "bilibili": "哔哩哔哩",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "xiaoyuzhou": "小宇宙",
    "apple_podcast": "Apple播客",
    "wechat_channels": "视频号",
    "twitter": "X",
    "generic": "自定义",
}

_PLATFORM_DISPLAY_KEYS = {
    "youtube": "web.platform.youtube",
    "bilibili": "web.platform.bilibili",
    "douyin": "web.platform.douyin",
    "xiaohongshu": "web.platform.xiaohongshu",
    "xiaoyuzhou": "web.platform.xiaoyuzhou",
    "apple_podcast": "web.platform.apple_podcast",
    "wechat_channels": "web.platform.wechat_channels",
    "twitter": "web.platform.twitter",
    "generic": "web.platform.generic",
}

_EXPORT_TYPE_KEYS = {
    "calibrated": "web.export.content_calibrated",
    "summary": "web.export.content_summary",
    "notes": "web.export.content_notes",
    "transcript": "web.export.content_transcript",
}

_EXPORT_TYPE_PAGE_KEYS = {
    "calibrated": "web.export.content_calibrated",
    "summary": "web.export.content_summary_page",
    "notes": "web.export.content_notes",
    "transcript": "web.export.content_transcript",
}


def _platform_display(platform: str) -> str:
    key = _PLATFORM_DISPLAY_KEYS.get(platform or "")
    if key:
        return t(key)
    return platform or ""


def _export_type_label(export_type: str, *, page: bool = False) -> str:
    keys = _EXPORT_TYPE_PAGE_KEYS if page else _EXPORT_TYPE_KEYS
    key = keys.get(export_type)
    return t(key) if key else export_type


def _untitled() -> str:
    return t("web.export.untitled")

# robots.txt：允许首页和分享页面被收录，禁止 API 和静态资源
_ROBOTS_TXT_TEMPLATE = """\
User-agent: *
Allow: /
Disallow: /api/
Disallow: /static/
Sitemap: {base_url}/sitemap.xml
"""

# sitemap.xml：仅包含首页，引导搜索引擎只收录首页
_SITEMAP_XML_TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{base_url}/</loc>
  </url>
</urlset>
"""


@router.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    """返回 robots.txt，允许首页被搜索引擎收录以建立域名信任."""
    base_url = get_base_url()
    content = _ROBOTS_TXT_TEMPLATE.format(base_url=base_url)
    return Response(content=content, media_type="text/plain")


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    """返回 sitemap.xml，仅包含首页以引导搜索引擎收录."""
    base_url = get_base_url()
    content = _SITEMAP_XML_TEMPLATE.format(base_url=base_url)
    return Response(content=content, media_type="application/xml")


def _render_home_html() -> str:
    """Landing page HTML for the current language (catalog-only)."""
    return render_home_html()


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home():
    """首页：简洁的服务介绍，供搜索引擎收录以建立域名信任."""
    return HTMLResponse(content=_render_home_html())


def resolve_export_file_path(
    cache_dir: str, export_type: str, transcript_type: Optional[str] = None,
) -> Optional[Path]:
    """根据导出类型解析缓存文件路径.

    统一三个导出入口(raw / page / export)的文件定位逻辑,避免重复。
    transcript 类型优先 FunASR JSON,缺失时降级到 CapsWriter TXT。

    Args:
        cache_dir: 缓存目录
        export_type: 导出类型(calibrated / summary / notes / transcript)

    Returns:
        Path: 对应的文件路径;若 export_type 不支持则返回 None
        （注意:返回的 Path 不保证存在,调用方需自行 .exists() 判断）
    """
    base = Path(cache_dir)
    if export_type == "calibrated":
        return base / "llm_calibrated.txt"
    if export_type == "summary":
        return base / "llm_summary.txt"
    if export_type == "notes":
        return base / "llm_notes.txt"
    if export_type == "transcript":
        funasr_file = base / "transcript_funasr.json"
        capswriter_file = base / "transcript_capswriter.txt"
        if transcript_type is not None:
            return funasr_file if transcript_type == "funasr" else capswriter_file
        return funasr_file if funasr_file.exists() else capswriter_file
    return None


def _read_plain_structured_enabled(
    app_config: Optional[Dict[str, Any]] = None,
) -> bool:
    """Read llm.structured_calibration_for_plain (default True; False on error)."""
    try:
        cfg = get_config() if app_config is None else app_config
        llm_cfg = (cfg or {}).get("llm") or {}
        return bool(llm_cfg.get("structured_calibration_for_plain", True))
    except Exception as exc:
        logger.warning(f"Failed to read llm.structured_calibration_for_plain: {exc}")
        return False


def _read_export_content(
    view_data: Dict[str, Any], file_path: Optional[Path], export_type: str
) -> Optional[str]:
    """Read export content; calibrated exports serve only the resolver's calibrated body.

    A bare original transcript must never answer the calibrated export: when the
    resolver selected the original source this returns None so all three export
    entry points keep their existing missing-artifact response, and the original
    transcript stays reachable through the "transcript" export type.
    """
    if export_type == "calibrated" and "transcript_source" in view_data:
        if view_data["transcript_source"] not in ("calibrated", "structured"):
            return None
        selected = view_data.get("transcript")
        return selected if isinstance(selected, str) and selected.strip() else None
    snapshot = view_data.get("artifact_snapshot")
    if snapshot is not None:
        # The resolver has already read this generation. Disk may now refer
        # to another generation, so export only the captured body.
        if export_type == "transcript":
            if snapshot.get("transcript_type") == "funasr":
                return snapshot.get("transcript_raw_text")
            return snapshot.get("transcript_data")
        return snapshot.get(f"llm_{export_type}")
    # Standalone callers without a view-token snapshot read the supplied file once.
    if not file_path:
        return None
    path = Path(file_path)
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def is_notes_export_generated(
    view_data: Dict[str, Any],
    export_type: str,
) -> bool:
    """Require the honest generated state before exposing the notes artifact."""
    return (
        export_type != "notes"
        or view_data.get("notes_state") == NotesStatus.GENERATED
    )


def _build_text_metadata_header(view_data: Dict[str, Any], export_type: str) -> str:
    """生成纯文本导出的 YAML front matter 风格元数据头.

    Args:
        view_data: 页面数据字典
        export_type: 导出类型（calibrated/summary/notes/transcript）

    Returns:
        包含元数据的字符串，以 '---' 分隔
    """
    raw_title = view_data.get("title", _untitled())
    title = re.sub(r"[\r\n\t]+", " ", str(raw_title)) if raw_title else _untitled()
    platform = view_data.get("platform", "unknown")
    source_url = view_data.get("url", "")
    content_type_cn = _export_type_label(export_type)
    from ...utils.timeutil.timezone_helper import get_configured_timezone
    export_date = datetime.now(get_configured_timezone()).strftime("%Y-%m-%d")

    lines = [
        "---",
        f"Title: {title}",
        f"Platform: {platform}",
        f"Type: {content_type_cn}",
    ]
    if source_url:
        lines.append(f"Source: {source_url}")
    lines.append(f"Export-Date: {export_date}")
    lines.append("---")
    lines.append("")  # 元数据与正文之间的空行

    return "\n".join(lines)


def _safe_header_value(value: str) -> str:
    """对自由文本进行 HTTP 响应头安全编码.

    编码规则:
    1. 值完全落在 0x20-0x7E、首字符与末字符均非空格/Tab、且不含 '%' 时原样输出；
    2. 否则整体进行 UTF-8 百分号编码 (urllib.parse.quote(..., safe=""))；
    3. 编码后头值上限 512 字节，在编码器内按字符边界截断原始值后编码（截断后先剥尾随空白再编码）。
    """
    if not value:
        return ""

    max_bytes = 512

    def is_clean_ascii(s: str) -> bool:
        if not s:
            return True
        if s[0] in (" ", "\t") or s[-1] in (" ", "\t"):
            return False
        if "%" in s:
            return False
        return all(0x20 <= ord(c) <= 0x7E for c in s)

    # 1. 原样输出分支
    if is_clean_ascii(value):
        if len(value.encode("ascii")) <= max_bytes:
            return value
        return value[:max_bytes].rstrip(" \t")

    # 2. 整体 UTF-8 百分号编码分支
    high = min(len(value), max_bytes)
    low = 1
    best = ""
    while low <= high:
        mid = (low + high) // 2
        cand = value[:mid].rstrip(" \t\r\n")
        encoded = quote(cand, safe="")
        if len(encoded.encode("ascii")) <= max_bytes:
            best = encoded
            low = mid + 1
        else:
            high = mid - 1
    return best


def _build_metadata_headers(view_data: Dict[str, Any], export_type: str) -> dict:
    """生成纯文本导出的 HTTP 自定义响应头.

    遵循 HTTP 头安全纪律，值经 _safe_header_value 安全编码.

    Args:
        view_data: 页面数据字典
        export_type: 导出类型（calibrated/summary/notes/transcript）

    Returns:
        包含自定义响应头的字典
    """
    type_map = {
        "calibrated": "calibrated",
        "summary": "summary",
        "notes": "notes",
        "transcript": "transcript",
    }

    title = view_data.get("title", _untitled())
    platform = view_data.get("platform", "unknown")
    source_url = view_data.get("url", "")
    content_type = type_map.get(export_type, export_type)

    headers = {
        "X-Document-Title": _safe_header_value(title),
        "X-Platform": _safe_header_value(platform),
        "X-Content-Type": content_type,
    }
    if source_url:
        headers["X-Source-URL"] = _safe_header_value(source_url)

    return headers


def _build_page_html(
    view_data: Dict[str, Any], export_type: str, body_html: str
) -> str:
    """生成用于 ?page= 导出的极简 HTML 页面.

    页面包含完整的 meta 标签（Open Graph 等），适合爬虫抓取，
    同时提供干净的阅读体验。

    Args:
        view_data: 页面数据字典
        export_type: 导出类型（calibrated/summary/notes/transcript）
        body_html: 已渲染的 HTML 正文内容

    Returns:
        完整的 HTML 字符串
    """
    import html as html_module

    title = view_data.get("title", _untitled())
    platform = view_data.get("platform", "unknown")
    content_type_cn = _export_type_label(export_type, page=True)
    source_url = view_data.get("url", "")

    # HTML 转义防止 XSS
    safe_title = html_module.escape(title)
    safe_platform = html_module.escape(platform)
    safe_content_type = html_module.escape(content_type_cn)
    source_link_html = render_source_link_html(
        source_url, t("web.export.source_link")
    )

    page_title = f"{safe_title} - {safe_content_type}"
    og_desc = html_module.escape(
        t(
            "web.export.og_desc",
            title=title,
            content_type=content_type_cn,
            platform=platform,
        )
    )
    html_lang = get_ui_language()
    og_loc = "en" if html_lang == "en" else "zh_CN"
    a7s_head = render_a7s_head_snippet()
    a7s_head = "\n" + "\n".join(f"    {line}" for line in a7s_head.splitlines()) if a7s_head else ""

    return f"""\
<!DOCTYPE html>
<html lang="{html_lang}">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{page_title}</title>
    <meta name="description" content="{og_desc}">
    <meta name="robots" content="noindex">
    <meta name="theme-color" content="#667eea">
    <meta property="og:title" content="{page_title}">
    <meta property="og:description" content="{og_desc}">
    <meta property="og:type" content="article">
    <meta property="og:locale" content="{og_loc}">
    <meta property="og:site_name" content="Video Transcript API">{a7s_head}
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
                         "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
            line-height: 1.8;
            color: #333;
            max-width: 800px;
            margin: 0 auto;
            padding: 32px 20px;
            background: #fafafa;
        }}
        article {{
            background: #fff;
            border-radius: 8px;
            box-shadow: 0 1px 8px rgba(0,0,0,0.06);
            padding: 40px;
        }}
        h1 {{
            font-size: 1.5rem;
            margin: 0 0 8px 0;
            line-height: 1.4;
        }}
        .meta {{
            color: #6b7280;
            font-size: 0.875rem;
            margin-bottom: 24px;
            padding-bottom: 16px;
            border-bottom: 1px solid #e5e7eb;
        }}
        .meta a {{ color: #667eea; text-decoration: none; }}
        .meta a:hover {{ text-decoration: underline; }}
        .content {{ font-size: 1rem; }}
        .content h1 {{ font-size: 1.3rem; }}
        .content h2 {{ font-size: 1.15rem; }}
        .content h3 {{ font-size: 1.05rem; }}
        .content p {{ margin: 0.8em 0; }}
        .content blockquote {{
            border-left: 3px solid #667eea;
            margin: 1em 0;
            padding: 0.5em 1em;
            color: #555;
            background: #f8f9ff;
        }}
        .content pre {{
            background: #f3f4f6;
            padding: 12px 16px;
            border-radius: 6px;
            overflow-x: auto;
            font-size: 0.9rem;
        }}
        .content table {{
            border-collapse: collapse;
            width: 100%;
            margin: 1em 0;
        }}
        .content th, .content td {{
            border: 1px solid #e5e7eb;
            padding: 8px 12px;
            text-align: left;
        }}
        .content th {{ background: #f9fafb; }}
    </style>
</head>
<body>
    <article>
        <h1>{safe_title}</h1>
        <div class="meta">
            <span>{safe_content_type}</span>
            {f' · <span>{safe_platform}</span>' if platform != 'unknown' else ''}
            {f' · {source_link_html}' if source_link_html else ''}
        </div>
        <div class="content">
            {body_html}
        </div>
    </article>
</body>
</html>"""


def handle_page_export(
    view_data: Dict[str, Any], export_type: str, view_token: Optional[str] = None
) -> Response:
    """处理 ?page= 模式导出请求，返回完整 HTML 页面.

    与 ?raw= 返回纯文本不同，此模式返回包含完整 meta 标签的 HTML 页面，
    正文经过 Markdown 渲染，适合爬虫抓取和浏览器阅读。

    Args:
        view_data: 页面数据字典
        export_type: 导出类型（calibrated/summary/transcript）

    Returns:
        HTMLResponse 包含完整 HTML 页面
    """
    # 1. 检查任务状态（复用 raw export 的状态检查逻辑）
    status = view_data.get("status")

    if status in ["queued", "processing"]:
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_calibrating')}</p></body></html>",
            status_code=202,
        )
    if status == "file_cleaned":
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_cleaned')}</p></body></html>",
            status_code=410,
        )
    if status == "failed":
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_failed')}</p></body></html>",
            status_code=500,
        )
    if status not in _CONTENT_VIEW_STATUSES:
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_status_abnormal', status=status)}</p></body></html>",
            status_code=400,
        )
    if not is_notes_export_generated(view_data, export_type):
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_notes_missing')}</p></body></html>",
            status_code=404,
        )

    # 2. 获取缓存目录
    cache_dir = view_data.get("cache_dir")
    if not cache_dir or ("artifact_snapshot" not in view_data and not os.path.exists(cache_dir)):
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_cache_missing')}</p></body></html>",
            status_code=404,
        )

    # 3. 根据导出类型确定文件路径
    file_path = resolve_export_file_path(
        cache_dir, export_type, (view_data.get("artifact_snapshot") or {}).get("transcript_type"),
    )
    if file_path is None:
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_unsupported')}</p></body></html>",
            status_code=400,
        )

    # 4. 读取导出正文；校对导出与查看页共用 resolver 选出的正文
    try:
        content = _read_export_content(view_data, file_path, export_type)
    except Exception as exc:
        logger.error("STORAGE_READ_FAILED: export file {}: {}", file_path, exc)
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.page_read_failed')}</p></body></html>",
            status_code=503 if isinstance(exc, OSError) else 500,
            headers={"X-VTA-Error-Code": "export_read_failed"},
        )
    if content is None:
        content_type_cn = _export_type_label(export_type)
        return HTMLResponse(
            content=f"<html><body><p>{t('web.export.file_missing', content_type=content_type_cn)}</p></body></html>",
            status_code=404,
        )

    # 5. 将内容渲染为 HTML（Markdown -> HTML）
    body_html = render_markdown_to_html(content)

    # 7. 构建完整 HTML 页面
    vt = (view_token or view_data.get("view_token") or "unknown")[:20]
    logger.info(f"Page export: type={export_type}, view_token={vt}")

    page_html = _build_page_html(view_data, export_type, body_html)

    # 构建 HTTP 自定义响应头
    custom_headers = _build_metadata_headers(view_data, export_type)

    return _with_view_csp(HTMLResponse(
        content=page_html,
        headers={
            "Cache-Control": "public, max-age=3600",
            "X-Robots-Tag": "noindex",
            **custom_headers,
        },
    ))


def sanitize_filename(filename: str) -> str:
    """
    清理文件名中的非法字符

    Args:
        filename: 原始文件名

    Returns:
        str: 清理后的安全文件名
    """
    # 移除或替换 Windows 和 Linux 中的非法字符
    invalid_chars = '<>:"/\\|?*'
    for char in invalid_chars:
        filename = filename.replace(char, "_")

    # 移除控制字符
    filename = "".join(char for char in filename if ord(char) >= 32)

    # 移除首尾空格和点
    filename = filename.strip(". ")

    # 如果文件名为空，返回默认值
    if not filename:
        filename = _untitled()

    return filename


def generate_download_filename(title: str, platform: str, content_type: str) -> str:
    """
    生成下载文件名：视频标题-校对文本-平台.txt

    Args:
        title: 视频标题
        platform: 平台名称（youtube/bilibili/douyin等）
        content_type: 内容类型（calibrated/summary/transcript）

    Returns:
        str: 格式化的文件名
    """
    # 清理标题中的非法字符
    safe_title = sanitize_filename(title)

    # 内容类型映射
    content_name = _export_type_label(content_type)
    platform_name = _platform_display(platform)

    # 限制标题长度，避免文件名过长
    max_title_length = 50
    if len(safe_title) > max_title_length:
        safe_title = safe_title[:max_title_length] + "..."

    return f"{safe_title}-{content_name}-{platform_name}.txt"


def handle_raw_export(
    view_data: Dict[str, Any], export_type: str, view_token: Optional[str] = None
) -> Response:
    """
    处理 Raw 模式导出请求（GitHub Raw 模式）

    Args:
        view_data: 页面数据
        export_type: 导出类型（calibrated/summary/transcript）

    Returns:
        Response: 纯文本响应
    """
    # 1. 检查任务状态
    status = view_data.get("status")

    if status in ["queued", "processing"]:
        return Response(
            content=t("web.export.raw_calibrating"),
            media_type="text/plain; charset=utf-8",
            status_code=202,
        )

    if status == "file_cleaned":
        return Response(
            content=t("web.export.raw_cleaned"),
            media_type="text/plain; charset=utf-8",
            status_code=410,
            headers={"X-VTA-Error-Code": "file_cleaned"},
        )

    if status == "failed":
        return Response(
            content=t("web.export.raw_failed"),
            media_type="text/plain; charset=utf-8",
            status_code=500,
            headers={"X-VTA-Error-Code": "task_failed"},
        )

    if status not in _CONTENT_VIEW_STATUSES:
        return Response(
            content=t("web.export.raw_status_abnormal", status=status),
            media_type="text/plain; charset=utf-8",
            status_code=400,
            headers={"X-VTA-Error-Code": "abnormal_task_status"},
        )
    if not is_notes_export_generated(view_data, export_type):
        return Response(
            content=t("web.export.raw_notes_missing"),
            media_type="text/plain; charset=utf-8",
            status_code=404,
            headers={"X-VTA-Error-Code": "notes_not_generated"},
        )

    # 2. 获取缓存目录
    cache_dir = view_data.get("cache_dir")
    if not cache_dir or ("artifact_snapshot" not in view_data and not os.path.exists(cache_dir)):
        return Response(
            content=t("web.export.raw_cache_missing"),
            media_type="text/plain; charset=utf-8",
            status_code=404,
            headers={"X-VTA-Error-Code": "cache_missing"},
        )

    # 3. 根据导出类型确定文件路径（优先 FunASR JSON，降级 CapsWriter TXT）
    file_path = resolve_export_file_path(
        cache_dir, export_type, (view_data.get("artifact_snapshot") or {}).get("transcript_type"),
    )
    if file_path is None:
        return Response(
            content=t("web.export.raw_unsupported", export_type=export_type),
            media_type="text/plain; charset=utf-8",
            status_code=400,
            headers={"X-VTA-Error-Code": "unsupported_export_type"},
        )

    # 4. 读取导出正文；校对导出与查看页共用 resolver 选出的正文
    try:
        content = _read_export_content(view_data, file_path, export_type)
    except Exception as exc:
        logger.error("STORAGE_READ_FAILED: export file {}: {}", file_path, exc)
        return Response(
            content=t("web.export.raw_read_failed"),
            media_type="text/plain; charset=utf-8",
            status_code=503 if isinstance(exc, OSError) else 500,
            headers={"X-VTA-Error-Code": "export_read_failed"},
        )
    if content is None:
        content_type_cn = _export_type_label(export_type)
        return Response(
            content=t("web.export.raw_file_missing", content_type=content_type_cn),
            media_type="text/plain; charset=utf-8",
            status_code=404,
            headers={"X-VTA-Error-Code": "artifact_missing"},
        )

    # 5. 返回纯文本响应，附带元数据头
    vt = (view_token or view_data.get("view_token") or "unknown")[:20]
    logger.info(f"Raw export: type={export_type}, view_token={vt}")

    # 在正文顶部添加 YAML front matter 元数据
    metadata_header = _build_text_metadata_header(view_data, export_type)
    content_with_metadata = metadata_header + content

    # 构建 HTTP 自定义响应头
    custom_headers = _build_metadata_headers(view_data, export_type)

    # 明确设置响应头，提高外部 AI 工具 (Gemini 等) URL fetcher 的兼容性
    content_bytes = content_with_metadata.encode("utf-8")
    return Response(
        content=content_bytes,
        media_type="text/plain",
        headers={
            "Content-Length": str(len(content_bytes)),
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex",
            **custom_headers,
        },
    )


@router.get("/add_task_by_web", response_class=HTMLResponse)
async def add_task_by_web(request: Request):
    """Web任务添加页面"""
    try:
        index_file = static_dir / "index.html"
        if index_file.exists():
            content = await asyncio.to_thread(index_file.read_text, encoding="utf-8")
            return HTMLResponse(content=inject_a7s_head(content))
        else:
            logger.error("Web任务添加页面文件不存在: {}", index_file)
            return HTMLResponse(
                content=t("web.viewer.index_missing"),
                status_code=404,
            )
    except Exception as exc:
        logger.exception("访问Web任务添加页面异常: {}", exc)
        raise HTTPException(status_code=500, detail="访问页面失败，请稍后重试")


@router.get("/export/{view_token}/{export_type}")
async def export_content(view_token: str, export_type: str, request: Request):
    """
    导出文件内容

    Args:
        view_token: 查看token
        export_type: 导出类型 (calibrated/summary/notes/transcript)

    Returns:
        FileResponse: 文件响应
    """
    try:
        plain_structured_enabled = _read_plain_structured_enabled()
        # 获取查看页面数据（同步 SQLite + 文件读取，线程池执行避免阻塞事件循环）
        view_data = await asyncio.to_thread(
            ViewTokenResolver(
                cache_manager,
                plain_structured_enabled=plain_structured_enabled,
            ).get_view_data_by_token,
            view_token,
        )
        if not view_data:
            return Response(
                content=t("web.export.raw_page_missing"),
                media_type="text/plain; charset=utf-8",
                status_code=404,
                headers={"X-VTA-Error-Code": "view_token_not_found"},
            )
        if view_data.get("status") in {"queued", "processing", "file_cleaned", "failed"}:
            return handle_raw_export(view_data, export_type, view_token)
        if not is_notes_export_generated(view_data, export_type):
            return Response(
                content=t("web.export.raw_notes_missing"),
                media_type="text/plain; charset=utf-8",
                status_code=404,
                headers={"X-VTA-Error-Code": "notes_not_generated"},
            )

        cache_dir = view_data.get("cache_dir")
        if not cache_dir or ("artifact_snapshot" not in view_data and not os.path.exists(cache_dir)):
            return Response(
                content=t("web.export.raw_cache_missing"),
                media_type="text/plain; charset=utf-8",
                status_code=404,
                headers={"X-VTA-Error-Code": "cache_missing"},
            )

        file_path = resolve_export_file_path(
            cache_dir, export_type, (view_data.get("artifact_snapshot") or {}).get("transcript_type"),
        )
        if file_path is None:
            return Response(
                content=t("web.export.raw_unsupported", export_type=export_type),
                media_type="text/plain; charset=utf-8",
                status_code=400,
                headers={"X-VTA-Error-Code": "unsupported_export_type"},
            )

        try:
            content = await asyncio.to_thread(
                _read_export_content, view_data, file_path, export_type
            )
        except Exception as exc:
            logger.error("STORAGE_READ_FAILED: export file {}: {}", file_path, exc)
            return Response(
                content=t("web.export.raw_read_failed"),
                media_type="text/plain; charset=utf-8",
                status_code=503 if isinstance(exc, OSError) else 500,
                headers={"X-VTA-Error-Code": "export_read_failed"},
            )
        if content is None:
            content_type_cn = _export_type_label(export_type)
            return Response(
                content=t("web.export.raw_file_missing", content_type=content_type_cn),
                media_type="text/plain; charset=utf-8",
                status_code=404,
                headers={"X-VTA-Error-Code": "artifact_missing"},
            )

        title = view_data.get("title", _untitled())
        platform = view_data.get("platform", "unknown")
        filename = generate_download_filename(title, platform, export_type)
        from urllib.parse import quote

        encoded_filename = quote(filename)

        # 在正文顶部添加 YAML front matter 元数据
        metadata_header = _build_text_metadata_header(view_data, export_type)
        content_with_metadata = metadata_header + content

        # 构建 HTTP 自定义响应头
        custom_headers = _build_metadata_headers(view_data, export_type)

        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_filename}",
            "X-Content-Type-Options": "nosniff",
            **custom_headers,
        }

        vt = (view_token or view_data.get("view_token") or "unknown")[:20]
        logger.info(
            "导出文件: {}, 文件名: {}, view_token: {}",
            export_type,
            filename,
            vt,
        )

        return Response(
            content=content_with_metadata,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    except StorageReadError as exc:
        return Response(
            content=t("web.export.raw_read_failed"),
            media_type="text/plain; charset=utf-8",
            status_code=exc.status_code,
            headers={"X-VTA-Error-Code": "storage_read_failed"},
        )
    except Exception as exc:
        logger.exception("导出文件异常: {}", exc)
        return Response(
            content=t("web.export.raw_export_failed"),
            media_type="text/plain; charset=utf-8",
            status_code=500,
            headers={"X-VTA-Error-Code": "export_failed"},
        )


def _derive_legacy_calibration_status(cal_stats: Dict[str, Any]) -> CalibrationStatus | None:
    """为没有 llm_status.json 的旧结构化缓存现算 calibration_status。

    口径统一走 utils.llm_status.derive_calibration_status_from_stats（与
    processor/通知完全同源）：总数为 0 或没有任何单元获得有效 LLM 修正
    （全 fallback/failed，或 dialog_counts.applied==0）→ none；存在降级/
    失败/低覆盖(partial) → partial；否则 full。旧缓存缺 partial_count/
    dialog_counts 时按接受过合并结果的单元数(total-degraded)默认计入。

    Args:
        cal_stats: llm_processed.json 里的 calibration_stats 字典（chunk 口径）

    Returns:
        CalibrationStatus 取值；字典不含已知口径字段时返回 None，由调用方处理
    """
    return derive_calibration_status_from_stats(cal_stats)


def _page_has_dialog_anchors(
    cache_dir_path: Path, plain_structured_enabled: bool = False
) -> bool:
    """True only when the success page will emit ``id=\"dlg-{i}\"`` anchors.

    Structured dialog rendering (``llm_processed.json`` with non-empty dialogs)
    is the only path that writes those ids. Timeline-only sources (YouTube
    subtitle / CapsWriter sidecar) can still produce chapters, but jumping to
    ``#dlg-N`` would be a dead jump on the public view page.

    The gate must mirror the rendering strategy: a plain-source structured
    artifact (top-level ``"mode": "plain_structured"``) is ignored when the
    ``llm.structured_calibration_for_plain`` switch is off, so the body falls
    back to plain rendering without anchors — chapter links would be dead.
    """
    import json

    processed_file = cache_dir_path / "llm_processed.json"
    if not processed_file.exists():
        return False
    try:
        with open(processed_file, "r", encoding="utf-8") as f:
            processed_data = json.load(f)
        if not isinstance(processed_data, dict):
            return False
        if (
            not plain_structured_enabled
            and processed_data.get("mode") == "plain_structured"
        ):
            return False
        dialogs = processed_data.get("dialogs")
        return isinstance(dialogs, list) and len(dialogs) > 0
    except Exception as exc:
        logger.warning(f"Failed to inspect llm_processed.json for dlg anchors: {exc}")
        return False


def _load_chapters_anchor_source(
    cache_dir_path: Path, snapshot: Optional[Dict[str, Any]] = None,
) -> list:
    """Load the current chapters anchor source for fingerprint re-check.

    Priority mirrors generation (coordinator / llm_ops input gradient):
    1. ``llm_processed.json`` dialogs (structured calibration output)
    2. timeline segments via ``load_segments`` (FunASR / CapsWriter JSON)

    Returns an empty list when nothing usable is found.
    """
    import json

    if snapshot is not None:
        dialogs = (snapshot.get("llm_processed") or {}).get("dialogs")
        if isinstance(dialogs, list) and dialogs:
            return dialogs
        return snapshot.get("segments") or []

    processed_file = cache_dir_path / "llm_processed.json"
    if processed_file.exists():
        try:
            with open(processed_file, "r", encoding="utf-8") as f:
                processed_data = json.load(f)
            dialogs = processed_data.get("dialogs") if isinstance(processed_data, dict) else None
            if isinstance(dialogs, list) and dialogs:
                return dialogs
        except Exception as exc:
            logger.warning(f"Failed to read llm_processed.json for chapters fingerprint: {exc}")

    try:
        from ...transcriber.segments import load_segments

        segments = load_segments(cache_dir_path)
        if isinstance(segments, list) and segments:
            return segments
    except Exception as exc:
        logger.warning(f"Failed to load timeline segments for chapters fingerprint: {exc}")

    return []


def _compute_anchor_fingerprint(segments: list) -> Optional[str]:
    """Recompute chapters fingerprint from the current anchor source.

    Uses the same filter + sha1 algorithm as ChaptersProcessor so a match
    means start_seg / #dlg-{i} still point at the same content.
    """
    if not segments:
        return None
    try:
        from ...llm.processors.chapters_processor import _compute_fingerprint
    except Exception as exc:
        logger.warning(f"Cannot import chapters fingerprint helper: {exc}")
        return None

    filtered_pairs = []
    for orig_idx, seg in enumerate(segments):
        if not isinstance(seg, dict):
            continue
        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        filtered_pairs.append((orig_idx, seg))
    if not filtered_pairs:
        return None
    try:
        return _compute_fingerprint(filtered_pairs)
    except Exception as exc:
        logger.warning(f"Failed to recompute chapters fingerprint: {exc}")
        return None


def load_notes_anchor_chapters(
    cache_dir_path: Optional[Path], snapshot: Optional[Dict[str, Any]] = None,
) -> Optional[list[Dict[str, Any]]]:
    """Load detailed-notes chapter anchors independently from jump gates.

    The returned list comes only from ``llm_chapters.json``. Fingerprint and
    ``jump_ok`` decisions belong to the transcript chapter data island and do
    not affect detailed-notes heading anchors.
    """
    import json

    if snapshot is not None:
        payload = snapshot.get("llm_chapters")
    else:
        if cache_dir_path is None:
            return None
        try:
            with open(cache_dir_path / "llm_chapters.json", "r", encoding="utf-8") as file:
                payload = json.load(file)
        except (OSError, ValueError):
            return None

    chapters = payload.get("chapters") if isinstance(payload, dict) else None
    if not isinstance(chapters, list) or not chapters:
        return None
    if not all(isinstance(chapter, dict) for chapter in chapters):
        return None
    return chapters


def _normalize_notes_heading_text(value: str) -> str:
    """Normalize rendered h2 text to browser-like plain heading text."""
    without_tags = re.sub(r"<[^>]*>", "", value)
    return re.sub(r"\s+", " ", unescape(without_tags)).strip()


# Match only the complete ``[HH:MM:SS - HH:MM:SS]`` prefix.
_NOTES_HEADING_TIME_PREFIX_RE = re.compile(
    r"^\[\d{2}:\d{2}:\d{2} - \d{2}:\d{2}:\d{2}\]\s*"
)


def _add_notes_chapter_anchors(
    notes_html: str,
    chapters: Optional[Sequence[Mapping[str, Any]]],
) -> str:
    """Add ids only when rendered h2 text matches the next chapter heading."""
    if not chapters:
        logger.warning("Notes chapter anchors skipped: chapter list unavailable")
        return notes_html

    try:
        expected_titles = []
        for chapter in chapters:
            chapter_index = chapter.get("index")
            title = chapter.get("title")
            if (
                isinstance(chapter_index, bool)
                or not isinstance(chapter_index, int)
                or not isinstance(title, str)
                or not title.strip()
            ):
                raise ValueError("invalid notes anchor chapter")
            expected_titles.append(
                _normalize_notes_heading_text(render_markdown_to_html("## " + title))
            )
    except Exception:
        logger.warning("Notes chapter anchors skipped: chapter list unavailable")
        return notes_html

    headings = []
    for match in re.finditer(
        r"<h2(?P<attributes>[^>]*)>(?P<content>.*?)</h2>",
        notes_html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        headings.append(
            {
                "match": match,
                "span": match.span(),
                "attributes": match.group("attributes") or "",
                "content": match.group("content"),
                "heading_text": _normalize_notes_heading_text(
                    match.group("content")
                ),
            }
        )

    assigned = {}
    pos = 0
    for chapter, expected_title in zip(chapters, expected_titles):
        timed_candidate = None
        bare_candidate = None
        for heading_index in range(pos, len(headings)):
            heading_text = headings[heading_index]["heading_text"]
            prefix_match = _NOTES_HEADING_TIME_PREFIX_RE.match(heading_text)
            if prefix_match and heading_text[prefix_match.end() :] == expected_title:
                timed_candidate = heading_index
                break
            if bare_candidate is None and heading_text == expected_title:
                bare_candidate = heading_index

        heading_index = (
            timed_candidate if timed_candidate is not None else bare_candidate
        )
        if heading_index is not None:
            assigned[heading_index] = chapter["index"]
            pos = heading_index + 1

    rebuilt = []
    last_end = 0
    for heading_index, heading in enumerate(headings):
        start, end = heading["span"]
        rebuilt.append(notes_html[last_end:start])
        chapter_index = assigned.get(heading_index)
        if chapter_index is None:
            rebuilt.append(heading["match"].group(0))
        else:
            attributes = re.sub(
                r"""\s+id\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
                "",
                heading["attributes"],
                flags=re.IGNORECASE,
            )
            rebuilt.append(
                f'<h2 id="notes-chapter-{chapter_index}"{attributes}>'
                f'{heading["content"]}</h2>'
            )
        last_end = end

    rebuilt.append(notes_html[last_end:])
    return "".join(rebuilt)


def _prepare_success_view(view_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    成功任务的视图准备：渲染 HTML、统计各阶段文本字数。

    包含大量同步文件读取与 Markdown 渲染，调用方需通过线程池执行，
    避免阻塞事件循环。会就地修改 view_data（summary_html / calibrated_html /
    chapters_data），返回 stats。
    """
    import json
    import math

    cache_dir = view_data.get("cache_dir")
    cache_dir_path = Path(cache_dir) if cache_dir else None
    snapshot = view_data.get("artifact_snapshot")

    def read_artifact(name: str):
        if snapshot is not None:
            if name.startswith("transcript_"):
                return snapshot["transcript_data"] if name.startswith(
                    f"transcript_{snapshot['transcript_type']}."
                ) else None
            return snapshot.get(Path(name).stem)
        # Standalone rendering callers can supply a directory without a token.
        path = cache_dir_path / name
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8")
        return json.loads(text) if path.suffix == ".json" else text

    if view_data.get("summary"):
        view_data["summary_html"] = render_markdown_to_html(view_data["summary"])
    if view_data.get("notes") and view_data.get("notes_state") == NotesStatus.GENERATED:
        rendered_notes = render_markdown_to_html(view_data["notes"])
        notes_anchor_chapters = load_notes_anchor_chapters(cache_dir_path, snapshot)
        view_data["notes_html"] = _add_notes_chapter_anchors(
            rendered_notes, notes_anchor_chapters
        )
    else:
        view_data["notes_html"] = None

    stats: Dict[str, Any] = {
        "original_length": 0,
        "calibrated_length": 0,
        "summary_length": 0,
        "notes_length": 0,
    }
    # Default: no chapters data island (only GENERATED + file renders).
    view_data["chapters_data"] = None
    # Chapters in the view shape, handed to the transcript renderer for
    # inline .chapter-anchor headers (loaded before rendering below).
    chapters_for_view: Optional[list] = None

    # T8 开关：plain 源结构化校对。开关关时渲染策略忽略 plain_structured 产物
    # （走原 plain 渲染），章节锚点判定必须遵守同一门控，否则会发出死链。
    # layering：renderer 不自己读配置，由 views 读好后传入。
    try:
        app_config = get_config()
        view_data["deep_read_prompt_presets"] = get_deep_read_prompt_presets(
            app_config, warning_logger=logger
        )
        plain_structured_enabled = _read_plain_structured_enabled(app_config)
    except Exception as exc:
        logger.warning(f"Failed to read llm.structured_calibration_for_plain: {exc}")
        view_data["deep_read_prompt_presets"] = get_deep_read_prompt_presets(
            {}, warning_logger=logger
        )
        plain_structured_enabled = False

    chapters_status: Optional[str] = None
    if snapshot is not None or (cache_dir_path and cache_dir_path.exists()):
        # 1. 计算原始转录字数
        funasr_data = read_artifact("transcript_funasr.json")
        if funasr_data is not None:
            try:
                from ...transcriber import FunASRSpeakerClient

                funasr_client = FunASRSpeakerClient()
                transcript_text = funasr_client.format_transcript_with_speakers(funasr_data)
                stats["original_length"] = len(transcript_text)
            except Exception as exc:
                logger.warning("FunASR original length formatting failed: {}", exc)
        else:
            stats["original_length"] = len(read_artifact("transcript_capswriter.txt") or "")
        for layer in ("calibrated", "summary", "notes"):
            stats[f"{layer}_length"] = len(read_artifact(f"llm_{layer}.txt") or "")

        # Prefer the explicit status sidecar over legacy structured statistics.
        status_data = read_artifact("llm_status.json")
        if status_data is not None:
            stats["calibration_status"] = status_data.get("calibration_status")
            if cal_stats := status_data.get("calibration_stats"):
                stats["calibration_stats"] = cal_stats
            chapters_status = status_data.get("chapters_status")
            if chapters_status is not None:
                stats["chapters_status"] = chapters_status
            if (notes_status := status_data.get("notes_status")) is not None:
                stats["notes_status"] = notes_status
        else:
            processed_data = read_artifact("llm_processed.json") or {}
            if cal_stats := processed_data.get("calibration_stats"):
                stats["calibration_stats"] = cal_stats
                stats["calibration_status"] = cal_stats.get(
                    "calibration_status"
                ) or _derive_legacy_calibration_status(cal_stats)

        # 5. Chapters data island (T11): only when status is GENERATED and
        # llm_chapters.json exists. Fingerprint mismatch keeps the data island
        # but marks every chapter jump_ok=False so the frontend never offers
        # a stale #dlg-{start_seg} jump. jump_ok chapters also get inline
        # .chapter-anchor headers in the transcript rendering below.
        if chapters_status == ChaptersStatus.GENERATED or chapters_status == "generated":
            chapters_payload = read_artifact("llm_chapters.json")
            if chapters_payload is not None:
                try:
                    stored_fp = None
                    if isinstance(chapters_payload, dict):
                        source = chapters_payload.get("source") or {}
                        if isinstance(source, dict):
                            stored_fp = source.get("fingerprint")
                    current_segments = _load_chapters_anchor_source(cache_dir_path, snapshot)
                    current_fp = _compute_anchor_fingerprint(current_segments)
                    fingerprint_match = bool(
                        stored_fp and current_fp and stored_fp == current_fp
                    )
                    # Jump targets require structured dialog anchors on the page
                    # (id="dlg-{i}"). Timeline-only sources may fingerprint-match
                    # but still have no anchors — do not offer dead #dlg jumps.
                    has_dlg_anchors = (
                        view_data.get("transcript_source") == "structured"
                        if "transcript_source" in view_data
                        else _page_has_dialog_anchors(
                            cache_dir_path, plain_structured_enabled
                        )
                    )
                    fingerprint_ok = fingerprint_match and has_dlg_anchors
                    if fingerprint_match and not has_dlg_anchors:
                        logger.info(
                            "Chapters fingerprint matches but page has no dlg anchors; "
                            "marking chapters not jumpable"
                        )
                    elif stored_fp and current_fp and not fingerprint_match:
                        logger.info(
                            "Chapters fingerprint mismatch; marking chapters not jumpable "
                            f"(stored={stored_fp[:12]}..., current={current_fp[:12]}...)"
                        )
                    elif not current_fp:
                        logger.info(
                            "Chapters fingerprint cannot be recomputed; "
                            "marking chapters not jumpable"
                        )
                    raw_chapters = (
                        chapters_payload.get("chapters")
                        if isinstance(chapters_payload, dict)
                        else None
                    )
                    chapters_for_view = []
                    if isinstance(raw_chapters, list):
                        for ch in raw_chapters:
                            if not isinstance(ch, dict):
                                continue
                            try:
                                start_seg = (
                                    int(ch["start_seg"])
                                    if ch.get("start_seg") is not None
                                    else None
                                )
                            except (TypeError, ValueError):
                                start_seg = None
                            try:
                                index = (
                                    int(ch["index"])
                                    if ch.get("index") is not None
                                    else 0
                                )
                            except (TypeError, ValueError):
                                index = 0
                            title = ch.get("title")
                            gist = ch.get("gist")
                            start_time = ch.get("start_time")
                            if not (
                                isinstance(start_time, (int, float))
                                and math.isfinite(start_time)  # NaN/inf guard
                            ):
                                start_time = None
                            chapters_for_view.append(
                                {
                                    "index": index,
                                    "title": "" if title is None else str(title),
                                    "gist": "" if gist is None else str(gist),
                                    "start_time": start_time,
                                    "start_seg": start_seg,
                                    "jump_ok": bool(
                                        fingerprint_ok and start_seg is not None
                                    ),
                                }
                            )
                    if chapters_for_view:
                        data_json = json.dumps(chapters_for_view, ensure_ascii=False)
                        # Escape every "<" as "\\u003c" (a valid JSON string
                        # escape that JSON.parse round-trips) so LLM text can
                        # neither close the data island nor re-open it via
                        # script-data double-escape (e.g. <!--<script>).
                        view_data["chapters_data"] = data_json.replace("<", "\\u003c")
                    else:
                        chapters_for_view = None
                except Exception as exc:
                    logger.error(f"Failed to prepare chapters data: {exc}")
                    view_data["chapters_data"] = None
                    chapters_for_view = None
            else:
                logger.debug(
                    "chapters_status=generated but llm_chapters.json missing; skip block"
                )

    # 页面正文由 resolver 选出的来源和内容确定驱动，不重跑目录策略。
    if "transcript_source" in view_data:
        selected_source = view_data["transcript_source"]
        view_data["calibrated_html"] = (
            render_calibrated_content_smart(
                cache_dir,
                plain_structured_enabled,
                chapters=chapters_for_view,
                transcript_source=selected_source,
                transcript_text=view_data.get("transcript"),
                structured_data=view_data.get("transcript_structured"),
            )
            if selected_source is not None
            else None
        )
    else:
        view_data["calibrated_html"] = render_calibrated_content_smart(
            cache_dir,
            plain_structured_enabled,
            chapters=chapters_for_view,
        )
    return stats


def _language_switch_url(request: Request, language: str) -> str:
    """Keep existing public-page query state when switching interface language."""
    query = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key != "lang"
    ]
    query.append(("lang", language))
    return f"{request.url.path}?{urlencode(query)}"


def _public_language_context(request: Request, language: str) -> Dict[str, str]:
    """Provide the active public language and query-preserving switch links."""
    return {
        "ui_language": language,
        "language_switch_zh": _language_switch_url(request, "zh-CN"),
        "language_switch_en": _language_switch_url(request, "en"),
    }


@router.get("/view/{view_token}", response_class=HTMLResponse)
async def view_transcript(
    view_token: str,
    request: Request,
    raw: Optional[str] = None,
    page: Optional[str] = None,
    lang: Optional[str] = None,
):
    try:
        ui_language = resolve_requested_language(lang)
    except ValueError:
        return Response(
            content=t("web.error.invalid_public_language"),
            media_type="text/plain; charset=utf-8",
            status_code=400,
            headers={"Cache-Control": "private, no-store"},
        )
    with ui_language_scope(ui_language):
        response = await _render_view_transcript(view_token, request, raw, page, ui_language)
    if lang is not None:
        response.headers["Cache-Control"] = "private, no-store"
    if isinstance(response, HTMLResponse):
        _with_view_csp(response)
    return response


async def _render_view_transcript(
    view_token: str,
    request: Request,
    raw: Optional[str],
    page: Optional[str],
    ui_language: str,
):
    try:
        plain_structured_enabled = _read_plain_structured_enabled()
        # 同步 SQLite + 文件读取，线程池执行避免阻塞事件循环
        view_data = await asyncio.to_thread(
            ViewTokenResolver(
                cache_manager,
                plain_structured_enabled=plain_structured_enabled,
            ).get_view_data_by_token,
            view_token,
        )
        if not view_data:
            if raw:
                return Response(
                    content=t("web.export.raw_page_missing"),
                    media_type="text/plain; charset=utf-8",
                    status_code=404,
                    headers={"X-VTA-Error-Code": "view_token_not_found"},
                )
            elif page:
                return HTMLResponse(
                    content=f"<html><body><p>{t('web.export.page_missing')}</p></body></html>",
                    status_code=404,
                    headers={"X-VTA-Error-Code": "view_token_not_found"},
                )
            else:
                return templates.TemplateResponse(
                    "error.html",
                    {
                        "request": request,
                        "message": t("web.error.message_token"),
                        "view_token": view_token,
                        **_public_language_context(request, ui_language),
                    },
                    status_code=404,
                    headers={"X-VTA-Error-Code": "view_token_not_found"},
                )

        # 如果请求导出原始文件（GitHub Raw 模式）
        if raw:
            return await asyncio.to_thread(
                handle_raw_export, view_data, raw, view_token
            )

        # 如果请求 HTML 页面导出（爬虫友好模式）
        if page:
            return await asyncio.to_thread(
                handle_page_export, view_data, page, view_token
            )

        if view_data.get("created_at"):
            view_data["created_at_display"] = format_datetime_for_display(
                view_data["created_at"]
            )
        if view_data.get("interrupted_at"):
            view_data["interrupted_at_display"] = format_datetime_for_display(
                view_data["interrupted_at"]
            )

        if view_data["status"] == "processing":
            return templates.TemplateResponse(
                "processing.html",
                {
                    "request": request,
                    **view_data,
                    **_public_language_context(request, ui_language),
                    "page_title": t(
                        "web.processing.page_title",
                        title=view_data.get("title") or t("web.processing.default_title"),
                    ),
                },
                status_code=202,
            )
        if view_data["status"] == "failed":
            return templates.TemplateResponse(
                "error.html",
                {
                    "request": request,
                    "message": view_data.get("error_message", t("web.error.message_failed")),
                    **view_data,
                    **_public_language_context(request, ui_language),
                },
                status_code=500,
            )
        if view_data["status"] == "file_cleaned":
            return templates.TemplateResponse(
                "cleaned.html",
                {
                    "request": request,
                    **view_data,
                    **_public_language_context(request, ui_language),
                },
                status_code=410,
            )
        stats: Dict[str, Any] = {"original_length": 0, "calibrated_length": 0, "summary_length": 0}
        if view_data["status"] in _CONTENT_VIEW_STATUSES:
            stats = await asyncio.to_thread(_prepare_success_view, view_data)
            view_data.pop("artifact_snapshot", None)

        def _read_share_card_for_view() -> tuple[Optional[Dict[str, Any]], Optional[str]]:
            """Load a contract-valid share card for the transcript page.

            Runs in a worker thread (SQLite/file IO). Missing dir, missing
            json, invalid contract, or a json deleted between load and stat
            all mean "no card": callers must not emit twitter/og image tags.
            """
            cache_dir = view_data.get("cache_dir")
            if not cache_dir:
                cache_data = ViewTokenResolver(cache_manager).get_cache_by_view_token(
                    view_token
                )
                cache_dir = (cache_data or {}).get("file_path")
            if not cache_dir or not os.path.isdir(cache_dir):
                return None, None
            card = load_share_card(cache_dir)
            if not card:
                return None, None
            try:
                mtime_ns = (Path(cache_dir) / CARD_FILENAME).stat().st_mtime_ns
            except FileNotFoundError:
                logger.warning(
                    "分享卡片 JSON 在读取后消失: view_token={}", view_token
                )
                return None, None
            return card, f"{get_base_url()}/og/{view_token}.png?v={mtime_ns}"

        share_card, og_image_url = await asyncio.to_thread(_read_share_card_for_view)
        share_overview = resolve_share_overview(
            view_data.get("summary") or "", share_card
        )

        return templates.TemplateResponse(
            "transcript.html",
            {
                "request": request,
                **view_data,
                "view_token": view_token,
                "stats": stats,
                "share_card": share_card,
                "share_overview": share_overview,
                "og_image_url": (
                    f"{og_image_url}&lang={ui_language}" if og_image_url else None
                ),
                **_public_language_context(request, ui_language),
            },
        )

    except Exception as exc:
        storage_failure = isinstance(exc, StorageReadError)
        if not storage_failure:
            logger.exception("查看转录页面异常: {}", exc)
        status = exc.status_code if storage_failure else 500
        headers = {"X-VTA-Error-Code": "storage_read_failed"} if storage_failure else None
        if raw:
            return Response(
                t("web.export.raw_read_failed"), status_code=status,
                headers=headers, media_type="text/plain",
            )
        return templates.TemplateResponse(
            "error.html",
            {
                "request": request,
                "message": t("web.error.message_view"),
                "view_token": view_token,
                **_public_language_context(request, ui_language),
            },
            status_code=status,
            headers=headers,
        )


@router.get("/og/{view_token}.png", include_in_schema=False)
async def og_share_card(view_token: str, lang: Optional[str] = None):
    """Serve the 1200x630 share-card PNG for a view token (X/Twitter card).

    404 when the token is unknown or the task has no contract-valid
    llm_share_card.json (no fallback card). The rendered og_card.{lang}.png is
    cached per UI language and reused while it is not older than the card JSON;
    a regenerated card JSON triggers a re-render. Old og_card.png is ignored.
    """
    try:
        ui_language = resolve_requested_language(lang)
    except ValueError:
        return Response(
            content=t("web.error.invalid_public_language"),
            media_type="text/plain; charset=utf-8",
            status_code=400,
            headers={"Cache-Control": "private, no-store"},
        )
    try:
        with ui_language_scope(ui_language):
            response = await _render_og_share_card(view_token, ui_language)
    except HTTPException as exc:
        if lang is None:
            raise
        headers = dict(exc.headers or {})
        headers["Cache-Control"] = "private, no-store"
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
            headers=headers,
        ) from exc
    if lang is not None:
        response.headers["Cache-Control"] = "private, no-store"
    return response


async def _render_og_share_card(view_token: str, ui_language: str) -> Response:
    try:
        cache_data = await asyncio.to_thread(
            ViewTokenResolver(cache_manager).get_cache_by_view_token, view_token
        )
    except StorageReadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=t("web.error.message_view")) from exc
    if not cache_data or not cache_data.get("file_path"):
        raise HTTPException(status_code=404, detail="share card not found")

    cache_dir = Path(cache_data["file_path"])
    card = await asyncio.to_thread(load_share_card, cache_dir)
    if not card:
        raise HTTPException(status_code=404, detail="share card not found")

    json_path = cache_dir / CARD_FILENAME
    png_path = cache_dir / png_filename(ui_language)

    def _cache_is_fresh() -> bool:
        if not png_path.is_file():
            return False
        return png_path.stat().st_mtime_ns >= json_path.stat().st_mtime_ns

    try:
        cache_fresh = _cache_is_fresh()
    except FileNotFoundError as exc:
        # A resummarize deletes llm_share_card.json / og_card.png between
        # load_share_card and the stat: treat as no card. Render errors
        # (e.g. missing font) must stay loud, so only stat is guarded.
        logger.warning("OG 卡片缓存文件在发送窗口内消失: view_token={}", view_token)
        raise HTTPException(status_code=404, detail="share card not found") from exc

    if not cache_fresh:
        web_config = get_config().get("web", {})
        await asyncio.to_thread(
            render_og_card,
            card,
            platform_display=_platform_display(cache_data.get("platform", "")),
            author=cache_data.get("author", ""),
            site_url=get_base_url(),
            font_path=web_config.get("og_font_path", DEFAULT_FONT_PATH),
            font_bold_path=web_config.get(
                "og_font_bold_path", DEFAULT_FONT_BOLD_PATH
            ),
            output_path=png_path,
        )
    # Starlette's FileResponse stats/opens the file at send time, outside
    # this handler: a resummarize deleting og_card.png in that window would
    # 500. Read eagerly so the deletion window is handled here (404 below);
    # render errors (e.g. missing font) stay loud in the block above.
    try:
        png_bytes = png_path.read_bytes()
    except FileNotFoundError as exc:
        logger.warning("OG 卡片缓存在读取前消失: view_token={}", view_token)
        raise HTTPException(status_code=404, detail="share card not found") from exc
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )
