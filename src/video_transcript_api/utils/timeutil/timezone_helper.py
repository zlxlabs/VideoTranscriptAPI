from datetime import date, datetime, timezone, timedelta, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from ..logging import setup_logger, load_config

logger = setup_logger("timezone_helper")


def parse_timezone_offset(timezone_str: str) -> Optional[tzinfo]:
    """
    解析时区字符串并返回 tzinfo 对象。

    支持格式：
    - UTC+8, UTC-5 (小时偏移)
    - UTC+08:30, UTC-05:30 (小时:分钟偏移)
    - UTC (UTC时间)
    - IANA 时区名，如 Asia/Shanghai, America/New_York

    Args:
        timezone_str: 时区字符串

    Returns:
        tzinfo 对象，解析失败返回 None
    """
    try:
        if not isinstance(timezone_str, str):
            return None
        raw = timezone_str.strip()
        if not raw:
            return None

        upper = raw.upper()

        if upper == "UTC":
            return timezone.utc

        if upper.startswith("UTC"):
            # 移除UTC前缀
            offset_str = upper[3:]

            if not offset_str:
                return timezone.utc

            # 判断正负号
            if offset_str[0] not in ['+', '-']:
                logger.warning(f"时区偏移格式错误: {raw}")
                return None

            sign = 1 if offset_str[0] == '+' else -1
            offset_str = offset_str[1:]

            # 解析时间偏移
            if ':' in offset_str:
                parts = offset_str.split(':')
                if len(parts) != 2:
                    logger.warning(f"时区偏移格式错误: {raw}")
                    return None
                hours = int(parts[0])
                minutes = int(parts[1])
            else:
                hours = int(offset_str)
                minutes = 0

            total_minutes = sign * (hours * 60 + minutes)
            offset = timedelta(minutes=total_minutes)
            return timezone(offset)

        try:
            return ZoneInfo(raw)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            logger.warning(f"不支持的时区格式: {raw} ({exc})")
            return None

    except (ValueError, IndexError) as e:
        logger.error(f"解析时区失败 {timezone_str}: {e}")
        return None


def get_configured_timezone() -> tzinfo:
    """
    获取配置的时区对象

    Returns:
        配置的 tzinfo 对象，默认为 UTC+8
    """
    try:
        config = load_config()
        timezone_str = config.get("web", {}).get("timezone", "UTC+8")

        parsed_tz = parse_timezone_offset(timezone_str)
        if parsed_tz is None:
            logger.warning(f"使用默认时区 UTC+8，因为配置的时区无效: {timezone_str}")
            return timezone(timedelta(hours=8))  # 默认UTC+8

        return parsed_tz

    except Exception as e:
        logger.error(f"获取时区配置失败: {e}")
        return timezone(timedelta(hours=8))  # 默认UTC+8


def get_configured_timezone_name() -> str:
    """返回当前生效的配置时区名称（如 Asia/Shanghai、UTC+8、UTC）。"""
    try:
        config = load_config()
        timezone_str = config.get("web", {}).get("timezone", "UTC+8")
        if isinstance(timezone_str, str) and parse_timezone_offset(timezone_str) is not None:
            return timezone_str.strip()
    except Exception as e:
        logger.error(f"获取时区配置名失败: {e}")
    return "UTC+8"


def _parse_utc_datetime(dt_str: str) -> Optional[datetime]:
    """解析数据库/ISO 时间字符串并归一化为 UTC aware datetime。"""
    if not dt_str or not isinstance(dt_str, str):
        return None
    raw = dt_str.strip()
    if not raw or (" " not in raw and "T" not in raw and "t" not in raw):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_utc_offset_label(target_tz: tzinfo, ref_dt: Optional[datetime] = None) -> str:
    """格式化给定时刻下的 UTC 偏移标签（如 UTC+8、UTC-5、UTC+05:30）。"""
    offset = target_tz.utcoffset(ref_dt if ref_dt is not None else datetime.now(target_tz))
    offset_seconds = int(offset.total_seconds()) if offset is not None else 0
    sign = "+" if offset_seconds >= 0 else "-"
    abs_seconds = abs(offset_seconds)
    offset_hours = abs_seconds // 3600
    offset_minutes = (abs_seconds % 3600) // 60
    if offset_minutes == 0:
        return f"UTC{sign}{offset_hours}"
    return f"UTC{sign}{offset_hours:02d}:{offset_minutes:02d}"


def local_date_range_to_utc_bounds(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """将配置时区的日历日起止转换为半开 UTC SQL 边界 [utc_start, utc_end_exclusive)。"""
    target_tz = get_configured_timezone()
    utc_start: Optional[str] = None
    utc_end_exclusive: Optional[str] = None
    if start_date:
        start_day = date.fromisoformat(start_date)
        start_local = datetime(start_day.year, start_day.month, start_day.day, tzinfo=target_tz)
        try:
            start_utc = start_local.astimezone(timezone.utc)
            utc_start = f"{start_utc.year:04d}-{start_utc.month:02d}-{start_utc.day:02d} {start_utc:%H:%M:%S}"
        except OverflowError:
            utc_start = None
    if end_date:
        end_day = date.fromisoformat(end_date)
        try:
            if end_day < date.max:
                next_day = end_day + timedelta(days=1)
                end_utc = datetime(next_day.year, next_day.month, next_day.day, tzinfo=target_tz).astimezone(timezone.utc)
            else:
                end_utc = datetime(9999, 12, 31, 23, 59, 59, tzinfo=target_tz).astimezone(timezone.utc) + timedelta(seconds=1)
            utc_end_exclusive = f"{end_utc.year:04d}-{end_utc.month:02d}-{end_utc.day:02d} {end_utc:%H:%M:%S}"
        except OverflowError:
            utc_end_exclusive = None
    return utc_start, utc_end_exclusive


def format_datetime_with_timezone(dt_str: str, output_format: str = "%Y-%m-%d %H:%M:%S") -> str:
    """
    将数据库中的UTC时间字符串转换为配置时区的格式化字符串

    Args:
        dt_str: 数据库中的时间字符串 (SQLite默认格式或ISO格式)
        output_format: 输出格式，默认为 YYYY-MM-DD HH:MM:SS

    Returns:
        格式化后的本地化时间字符串
    """
    try:
        if not dt_str:
            return ""

        utc_dt = _parse_utc_datetime(dt_str)
        if utc_dt is None:
            logger.warning(f"无法解析时间格式: {dt_str}")
            return dt_str

        target_tz = get_configured_timezone()
        local_dt = utc_dt.astimezone(target_tz)
        return local_dt.strftime(output_format)

    except Exception as e:
        logger.error(f"时间转换失败 {dt_str}: {e}")
        return dt_str  # 出错时返回原始字符串


def format_datetime_for_display(dt_str: str) -> str:
    """
    为web页面显示格式化时间

    Args:
        dt_str: 数据库中的时间字符串

    Returns:
        用户友好的时间显示格式
    """
    try:
        target_tz = get_configured_timezone()
        utc_dt = _parse_utc_datetime(dt_str)
        if utc_dt is not None:
            local_dt = utc_dt.astimezone(target_tz)
            formatted_time = local_dt.strftime("%Y年%m月%d日 %H:%M")
            tz_display = _format_utc_offset_label(target_tz, local_dt)
        else:
            formatted_time = "" if not dt_str else dt_str
            tz_display = _format_utc_offset_label(target_tz)

        return f"{formatted_time} ({tz_display})"

    except Exception as e:
        logger.error(f"格式化显示时间失败 {dt_str}: {e}")
        return dt_str

def get_current_time_display() -> str:
    """
    获取当前时间的显示格式
    
    Returns:
        当前时间的格式化字符串
    """
    try:
        target_tz = get_configured_timezone()
        current_time = datetime.now(target_tz)
        return current_time.strftime("%Y年%m月%d日 %H:%M")
    except Exception as e:
        logger.error(f"获取当前时间失败: {e}")
        return datetime.now().strftime("%Y年%m月%d日 %H:%M")
