"""响应模型、URL/元数据归一化与鉴权入口（自 ``transcription.py`` 拆出）。

职责边界：

* :class:`TranscribeResponse` —— 转录类 API 的统一响应模型；
* :func:`extract_filename_from_url` / :func:`generate_media_id_from_url` ——
  URL 到文件名 / media_id 的确定性派生；
* :func:`merge_metadata` / :func:`finalize_presentation_metadata` —— 元数据合并
  与写边界处的展示字段定稿（含 issue #484 的标题/作者单行化归一化）；
* :func:`verify_token` —— 多用户 Bearer 令牌鉴权入口。

门面访问约定：``logger`` 与 ``user_manager`` 是 ``transcription`` 门面上被测试
monkeypatch 的属性，本模块一律在**函数体内**通过
``from . import transcription as _facade`` 动态读取。
"""

import os
from typing import Any, Dict, Optional

from fastapi import Header, Request
from pydantic import BaseModel, Field

from ..context import ApiError
from ...utils.metadata_text import normalize_media_author, normalize_media_title


class TranscribeResponse(BaseModel):
    """转录响应数据模型"""

    code: int = Field(200, description="状态码")
    message: str = Field("success", description="状态信息")
    data: Optional[Dict[str, Any]] = Field(None, description="响应数据")


def extract_filename_from_url(url: str) -> str:
    """
    从URL中提取文件名

    参数:
        url: URL地址

    返回:
        str: 提取的文件名，如果无法提取则返回空字符串
    """
    try:
        from urllib.parse import urlparse, unquote
        parsed_url = urlparse(url)
        path = unquote(parsed_url.path)
        filename = os.path.basename(path)
        # 移除扩展名
        if filename:
            return os.path.splitext(filename)[0]
        return ""
    except Exception:
        return ""


def generate_media_id_from_url(url: str) -> str:
    """
    从URL生成唯一的media_id

    参数:
        url: URL地址

    返回:
        str: 16位哈希字符串
    """
    import hashlib
    return hashlib.md5(url.encode()).hexdigest()[:16]


def _presentation_text(value: Any) -> str:
    """非字符串的展示字段一律当空串（写入边界不做类型猜测）。"""
    return value if isinstance(value, str) else ""


def normalize_presentation_fields(
    title: Any, author: Any, description: Any
) -> tuple[str, str, str]:
    """写入边界处的展示字段归一化（issue #484）。

    标题单行化并限宽，被改动的原文无损保存进 description；作者单行化并限宽。
    ``merge_metadata`` 与 ``finalize_presentation_metadata`` 共用同一进出口，
    保证自动解析值、override 值与 get_metadata 重试值走同一套规则。
    """
    normalized_title, normalized_description = normalize_media_title(
        _presentation_text(title), _presentation_text(description)
    )
    return (
        normalized_title,
        normalize_media_author(_presentation_text(author)),
        normalized_description,
    )


def merge_metadata(parsed_metadata: Optional[dict], metadata_override: Optional[dict], url: str) -> dict:
    """
    合并解析的元数据和用户提供的元数据覆盖

    参数:
        parsed_metadata: 从url解析的元数据（可能为None）
        metadata_override: 用户提供的元数据覆盖（可能为None）
        url: 平台链接（用于生成默认值）

    返回:
        dict: 合并后的完整元数据
    """
    from . import transcription as _facade

    logger = _facade.logger

    # 步骤1：元数据合并
    if parsed_metadata is not None:
        # 解析成功：metadata_override 作为补充
        # 注意：过滤掉 metadata_override 中的 None 值和空字符串，避免覆盖解析出的有效值
        filtered_override = {
            k: v
            for k, v in (metadata_override or {}).items()
            if v is not None and (not isinstance(v, str) or v.strip())
        }
        final_metadata = {**parsed_metadata, **filtered_override}
        logger.info("元数据解析成功，使用 metadata_override 作为补充")

        # 字段名标准化：将 video_title 映射为 title（如果存在）
        if 'video_title' in final_metadata and 'title' not in final_metadata:
            final_metadata['title'] = final_metadata['video_title']
            logger.debug("已将 video_title 映射为 title")
    else:
        # 解析失败或未提供：metadata_override 作为覆盖
        final_metadata = metadata_override or {}
        logger.info("元数据解析失败或未提供，使用 metadata_override 作为覆盖")

    # 步骤2：展示字段在写入边界归一化（issue #484）：视频号/Twitter/TikTok 会把
    # 整段多行文案当标题，这里统一单行化，被改动的原文保底进 description。
    normalized_title, normalized_author, normalized_description = normalize_presentation_fields(
        final_metadata.get('title'),
        final_metadata.get('author'),
        final_metadata.get('description'),
    )
    final_metadata['title'] = normalized_title
    final_metadata['author'] = normalized_author
    final_metadata['description'] = normalized_description

    # 步骤3：填充默认值（如果仍然缺失或为空）
    # 注意：不能用 setdefault，因为它不会覆盖空字符串或 None
    if not final_metadata['title']:
        final_metadata['title'] = extract_filename_from_url(url) or "Untitled"
    if not final_metadata['author']:
        final_metadata['author'] = "Unknown"

    # 步骤4：兜底值同样要满足 I1（单行）/I2（限宽）：文件名可能含换行或超宽，
    # 兜底后必须再过一次归一化。
    normalized_title, normalized_author, normalized_description = normalize_presentation_fields(
        final_metadata['title'], final_metadata['author'], final_metadata['description']
    )
    final_metadata['title'] = normalized_title or "Untitled"
    final_metadata['author'] = normalized_author or "Unknown"
    final_metadata['description'] = normalized_description
    # ``video_title`` 是同一个展示字段的旧名，兜底后必须跟 title 完全一致，
    # 不能出现“title=兜底文件名、video_title=已完成归一化的空串”这种分叉。
    if 'video_title' in final_metadata:
        final_metadata['video_title'] = final_metadata['title']
    final_metadata.setdefault('platform', 'generic')
    if not final_metadata.get('video_id'):
        final_metadata['video_id'] = generate_media_id_from_url(url)

    logger.info(
        f"最终元数据: platform={final_metadata['platform']}, "
        f"video_id={final_metadata['video_id']}, "
        f"title={final_metadata['title'][:50]}, "
        f"author={final_metadata['author']}"
    )

    return final_metadata


def finalize_presentation_metadata(
    *,
    downloader: Optional[Any],
    url: str,
    metadata_override: Optional[dict],
    title: str,
    author: str,
    description: str,
) -> tuple[str, str, str]:
    """Persist-boundary resolver for presentation fields.

    1. Apply non-empty metadata_override fields.
    2. If title or author still blank and downloader is not None, try
       downloader.get_metadata(url) and fill blanks only.
    3. If title still blank: extract_filename_from_url(url) or "Untitled".
    4. If author still blank: "Unknown".
    get_metadata exceptions are logged and swallowed.

    Args:
        downloader: Downloader instance for metadata retry, or None to skip.
        url: Platform URL passed to get_metadata on retry.
        metadata_override: User-provided metadata overrides.
        title: Current presentation title candidate.
        author: Current presentation author candidate.
        description: Current presentation description candidate.

    Returns:
        Tuple of finalized (title, author, description).

    展示字段在兜底之前先过一遍写入边界归一化（issue #484）：标题/作者单行化并
    限宽，标题被改动的原文无损保存进 description。
    """
    from . import transcription as _facade

    logger = _facade.logger

    def _accepted_str(value: Any) -> str:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
        return ""

    resolved_title = _accepted_str(title)
    resolved_author = _accepted_str(author)
    # description 一律原样传递（不 strip）：I5 要求输入 description 的逐字内容
    # 仍是输出的子串；“是否为空”只在下面用 == "" 判断（决策 4）。
    resolved_description = _presentation_text(description)

    if metadata_override:
        override_title = _accepted_str(metadata_override.get("title")) or _accepted_str(
            metadata_override.get("video_title")
        )
        if override_title:
            resolved_title = override_title
        override_author = _accepted_str(metadata_override.get("author"))
        if override_author:
            resolved_author = override_author
        if "description" in metadata_override:
            # 决策 5：override 的 description 不能把 merge_metadata 已补进
            # description 的原文覆盖丢失，两边按序合并（原文在前）。
            override_description = _presentation_text(metadata_override.get("description"))
            if override_description and override_description not in resolved_description:
                if resolved_description:
                    resolved_description = resolved_description + "\n\n" + override_description
                else:
                    resolved_description = override_description

    needs_retry = not resolved_title or not resolved_author
    if needs_retry and downloader is not None:
        try:
            metadata_obj = downloader.get_metadata(url)
            if not resolved_title:
                resolved_title = _accepted_str(metadata_obj.title)
            if not resolved_author:
                resolved_author = _accepted_str(metadata_obj.author)
            if resolved_description == "":
                resolved_description = _presentation_text(metadata_obj.description)
        except Exception as exc:
            logger.warning(f"[presentation metadata] get_metadata retry failed: {exc}")

    # 归一化必须先于兜底：标题整段只剩表情/标点时归一化为空串，此时才轮到
    # extract_filename_from_url / "Untitled" 与 "Unknown" 接手。
    resolved_title, resolved_author, resolved_description = normalize_presentation_fields(
        resolved_title, resolved_author, resolved_description
    )

    if not resolved_title:
        resolved_title = extract_filename_from_url(url) or "Untitled"
    if not resolved_author:
        resolved_author = "Unknown"

    # 兜底值也要满足 I1/I2（文件名可能含换行或超宽）。
    resolved_title, resolved_author, resolved_description = normalize_presentation_fields(
        resolved_title, resolved_author, resolved_description
    )

    return resolved_title or "Untitled", resolved_author or "Unknown", resolved_description


async def verify_token(authorization: str = Header(None), request: Request = None):
    """
    验证API令牌（支持多用户）
    """
    from . import transcription as _facade

    logger = _facade.logger
    user_manager = _facade.user_manager

    if not authorization:
        logger.warning("请求未提供Authorization头")
        raise ApiError(401, "authorization_token_missing")

    token_parts = authorization.split()
    if len(token_parts) != 2 or token_parts[0].lower() != "bearer":
        logger.warning("授权令牌格式错误")
        raise ApiError(401, "authorization_token_malformed")

    token = token_parts[1]
    user_info = user_manager.validate_token(token)
    if not user_info:
        logger.warning("Authorization token rejected")
        raise ApiError(401, "authorization_token_invalid")

    logger.debug(f"用户认证成功: {user_info.get('user_id')}")
    if request:
        request.state.user_info = user_info
    return user_info

