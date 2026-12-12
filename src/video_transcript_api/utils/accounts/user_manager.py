"""
用户配置管理模块

提供多用户配置的加载、验证和管理功能。
"""

import os
import hashlib
import json
import threading
import re
from pathlib import Path
from typing import Optional, Dict, Any, List
from ..logging import setup_logger

logger = setup_logger("user_manager")

# Sentinel for "no rejection has been warned about yet". Distinct from the
# ``None`` key used for a missing users.json so the first missing-file reload
# does warn.
_UNWARNED = object()

ALLOWED_PERMISSIONS = frozenset({"recalibrate", "delete", "admin", "edit_metadata"})
RESERVED_USER_IDS = frozenset({"legacy_user"})
USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_WHITESPACE_PATTERN = re.compile(r"\s")

# 测试隔离专用的路径覆盖环境变量（V4 修复，PR3 review hardening）：镜像
# main.py 已有的 VTAPI_CONFIG 惯例（同样是“未设置时行为完全不变，仅供测试
# 注入覆盖路径”的环境变量 seam）。真实启动（--start 与 --check-config）
# 都不会设置这个变量，所以生产路径解析——以及 --check-config 与真实启动
# 之间必须保持一致的路径解析（见 api/context.py::_validate_users_json 的
# docstring）——完全不受影响。唯一用途：tests/unit/test_runtime_lifecycle.py
# 的 --check-config 子进程测试此前直接读写真实的
# <project_root>/config/users.json（该文件被 .gitignore 排除、可能存有
# 真实凭证）来注入测试内容，测试被强杀或并发运行都可能污染/丢失开发者
# 本地的真实文件；用这个环境变量在子进程里指向一个隔离的临时文件，彻底
# 不再触碰真实路径。
USERS_CONFIG_PATH_ENV_OVERRIDE = "VTAPI_USERS_JSON"


class UserConfigError(ValueError):
    """Raised when an existing users.json violates the identity contract."""


class UserManager:
    """用户配置管理器"""
    
    def __init__(self, users_config_path: str = None, fallback_config: Dict[str, Any] = None):
        """
        初始化用户管理器

        Args:
            users_config_path: 用户配置文件路径。未显式传入时，
                先看 VTAPI_USERS_JSON 环境变量（仅供测试隔离注入，
                见上方 USERS_CONFIG_PATH_ENV_OVERRIDE 的说明），仍未设置则回退到
                默认的 config/users.json。
            fallback_config: 回退配置（单token模式）
        """
        if users_config_path is None:
            users_config_path = os.environ.get(USERS_CONFIG_PATH_ENV_OVERRIDE)
        if users_config_path is None:
            # 默认用户配置文件路径
            project_root = Path(__file__).resolve().parents[4]
            users_config_path = project_root / "config" / "users.json"

        self.users_config_path = str(users_config_path)
        self.fallback_config = fallback_config or {}
        self._users_data = {}
        # sha256 of the bytes that produced the currently visible table. None
        # until a users.json has been loaded successfully (missing file).
        self._users_digest: Optional[str] = None
        # Key of the last rejected read/validation, so a persistent problem
        # warns once while a still-broken file keeps being retried.
        self._warned_rejection: Any = _UNWARNED
        self._lock = threading.Lock()
        self._load_users_config()
        self._log_notify_profiles()
        
        logger.info(f"用户管理器初始化完成，配置文件: {self.users_config_path}")
    
    def _log_notify_profiles(self):
        """按用户打一行 NOTIFY_PROFILE（不含地址），供部署后核对通知渠道 (C1)。

        channels 语义与 C1 后的投递行为一致：多用户非 legacy 用户的渠道由
        自身 webhook 配置决定，空配置 = 不发；legacy 单 token 回退用户保留
        全局目标。reload_config 热更新后同样重打。
        """
        with self._lock:
            users = list(self._users_data.values())
        if users:
            for user_info in users:
                channels = self._notify_channels_for(user_info.get("wechat_webhook"), user_info.get("feishu_webhook"))
                logger.info(
                    f"NOTIFY_PROFILE user_id={user_info.get('user_id')} channels={channels}"
                )
            return
        fallback_wechat = self.fallback_config.get("wechat")
        fallback_feishu = self.fallback_config.get("feishu")
        # fallback_config 的结构合法性由 config 校验器（load_and_validate_config）
        # 负责，本方法只读不判错：非 dict 的段按未配置处理，不抢先炸出与
        # 真实原因无关的 AttributeError。
        wechat_webhook = (
            fallback_wechat.get("webhook") if isinstance(fallback_wechat, dict) else None
        )
        feishu_webhook = (
            fallback_feishu.get("webhook") if isinstance(fallback_feishu, dict) else None
        )
        logger.info(
            f"NOTIFY_PROFILE user_id=legacy_user "
            f"channels={self._notify_channels_for(wechat_webhook, feishu_webhook)}"
        )

    @staticmethod
    def _notify_channels_for(wechat_webhook, feishu_webhook) -> list:
        channels = []
        if wechat_webhook:
            channels.append("wechat")
        if feishu_webhook:
            channels.append("feishu")
        return channels
    
    @staticmethod
    def _validate_users(config_data: Any) -> Dict[str, Dict[str, Any]]:
        if not isinstance(config_data, dict):
            raise UserConfigError("users configuration root must be an object")
        users = config_data.get("users")
        if not isinstance(users, dict) or not users:
            raise UserConfigError("users must be a non-empty object")

        validated: Dict[str, Dict[str, Any]] = {}
        seen_user_ids = set()
        for index, (api_key, user_info) in enumerate(users.items(), start=1):
            label = f"user entry {index}"
            if not isinstance(api_key, str) or not api_key:
                raise UserConfigError(f"{label} has an empty API token")
            # 真实鉴权 transcription.py::verify_token 用
            # `authorization.split()`（按任意空白切分）要求
            # `Bearer <token>` 恰好两段；token 键本身含任意空白字符会让
            # 该用户永久无法通过鉴权（不是偶发失败，是从写入配置起就锁
            # 死），此前只查非空对此没有察觉。错误信息只用序号定位，不
            # 回显 token 值本身，避免把凭证写进日志（ci-gate review）。
            if _WHITESPACE_PATTERN.search(api_key):
                raise UserConfigError(f"{label} has an API token containing whitespace")
            if not isinstance(user_info, dict):
                raise UserConfigError(f"{label} must be an object")

            user_id = user_info.get("user_id")
            if not isinstance(user_id, str) or not USER_ID_PATTERN.fullmatch(user_id):
                raise UserConfigError(f"{label}.user_id is missing or invalid")
            if user_id in RESERVED_USER_IDS:
                raise UserConfigError(f"{label}.user_id is reserved")
            if user_id in seen_user_ids:
                raise UserConfigError(f"duplicate user_id: {user_id}")
            seen_user_ids.add(user_id)

            name = user_info.get("name")
            if not isinstance(name, str) or not name.strip():
                raise UserConfigError(f"{label}.name must be a non-empty string")
            permissions = user_info.get("permissions", [])
            if not isinstance(permissions, list) or any(
                not isinstance(permission, str) or permission not in ALLOWED_PERMISSIONS
                for permission in permissions
            ):
                raise UserConfigError(f"{label}.permissions contains an invalid permission")
            enabled = user_info.get("enabled", True)
            if not isinstance(enabled, bool):
                raise UserConfigError(f"{label}.enabled must be a boolean")
            validated[api_key] = dict(user_info)
            validated[api_key]["permissions"] = list(permissions)
            validated[api_key]["enabled"] = enabled
        return validated

    def _read_users_file_bytes(self) -> Optional[bytes]:
        """
        users.json 的原始字节；文件不存在返回 None（legacy fallback）。

        其他 OSError（例如 PermissionError）原样上抛，由调用方决定是失败
        还是保留旧表。
        """
        try:
            return Path(self.users_config_path).read_bytes()
        except FileNotFoundError:
            return None

    def _validate_users_bytes(self, raw: bytes) -> Dict[str, Dict[str, Any]]:
        try:
            return self._validate_users(json.loads(raw))
        except UserConfigError:
            raise
        except Exception as exc:
            raise UserConfigError(f"failed to load users configuration: {exc}") from exc

    @staticmethod
    def _content_digest(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def _load_users_config(self):
        """Validate completely, then atomically replace the visible map."""
        raw = self._read_users_file_bytes()
        validated = {} if raw is None else self._validate_users_bytes(raw)
        digest = None if raw is None else self._content_digest(raw)
        with self._lock:
            self._users_data = validated
            self._users_digest = digest
        if validated:
            logger.info("Loaded {} configured users", len(validated))
        else:
            logger.info("Users configuration is missing; legacy fallback mode is active")
    
    def reload_config(self):
        """Validate then swap; failures preserve the last-known-good map."""
        logger.info("Reloading users configuration")
        raw = self._read_users_file_bytes()
        if raw is None:
            raise UserConfigError("users configuration file not found during reload")
        validated = self._validate_users_bytes(raw)
        digest = self._content_digest(raw)
        with self._lock:
            self._users_data = validated
            self._users_digest = digest
        self._log_notify_profiles()
        return True

    def _warn_kept_previous(self, key: Any, reason: str) -> None:
        """Keep the last-known-good table and warn at most once per key.

        Caller holds self._lock. ``key`` is the digest of the rejected content,
        ``None`` for a missing file, or ``"<ExceptionName>:<errno>"`` for a
        read failure, so a persistent problem warns once while a distinct
        later failure warns again. The digest of the last successful load is
        deliberately left untouched: the next authentication retries.
        """
        if key == self._warned_rejection:
            return
        self._warned_rejection = key
        logger.warning(
            f"users-file-invalid-kept-previous "
            f"path={self.users_config_path} reason={reason}"
        )

    def _reload_if_changed(self) -> None:
        """
        按内容摘要惰性重载 users.json：下一次鉴权即生效，无需重启。

        每次鉴权前读原始字节并算 sha256，与上一份成功加载内容的摘要比较，
        不同才「先校验、后替换」。用内容本身而不是文件元数据判定：同一
        inode 原地改写、同长度改写、时间戳粒度内的改动都不会漏判。
        users.json 只有几十行，一次读取加哈希的成本远低于一次鉴权本身的
        日志与权限判定开销。
        读取或校验失败时保留上一份有效表，留一条可 grep 的 warning，且
        不更新已记录的摘要，下一次鉴权会重试。绝不把非法文件或读不到的
        文件当成空表：空表会让多用户模式退回单 token 模式。
        """
        try:
            raw = self._read_users_file_bytes()
        except OSError as exc:
            with self._lock:
                self._warn_kept_previous(
                    f"{type(exc).__name__}:{exc.errno}",
                    f"{type(exc).__name__}: {exc}",
                )
            return
        if raw is None:
            with self._lock:
                self._warn_kept_previous(
                    None,
                    "UserConfigError: users configuration file not found during reload",
                )
            return
        digest = self._content_digest(raw)
        if digest == self._users_digest:
            return
        with self._lock:
            if digest == self._users_digest:
                return
            try:
                validated = self._validate_users_bytes(raw)
            except UserConfigError as exc:
                self._warn_kept_previous(digest, f"{type(exc).__name__}: {exc}")
                return
            self._users_data = validated
            self._users_digest = digest
        self._log_notify_profiles()
    
    def validate_token(self, token: str) -> Optional[Dict[str, Any]]:
        """
        验证API令牌并返回用户信息
        
        Args:
            token: API令牌
            
        Returns:
            dict: 用户信息，如果令牌无效则返回None
        """
        # users.json 改动（禁用 key / 换 key / 整份替换）在下一次鉴权前生效，
        # 不需要重启进程。
        self._reload_if_changed()
        # 首先检查多用户配置
        # 单次读取 self._users_data 到局部变量再 .get()，避免 TOCTOU：
        # 原写法先 `token in self._users_data` 再 `self._users_data[token]`
        # 是两次独立的属性读取，若 reload_config() 恰好在两次读取之间原子地
        # 换掉了字典引用（新字典不含该 token），第二次读取会 KeyError，
        # 把一次正常的 401 拒绝变成 500（ci-gate review）。
        user_info_raw = self._users_data.get(token)
        if user_info_raw is not None:
            user_info = user_info_raw.copy()

            # 检查用户是否启用
            if not user_info.get("enabled", True):
                logger.warning(f"用户已禁用: {user_info.get('user_id', 'unknown')}")
                return None

            # 添加API密钥到用户信息中
            user_info["api_key"] = token

            # is_legacy 是内部保留字段，只能由本函数下方的单 token 回退分支
            # 显式赋予 True，代表"系统所有者"这个特殊身份（如
            # /api/audit/stats 用它判定是否可以查看全局 token 用量聚合）。
            # 多用户配置来自外部可编辑的 users.json/config.jsonc，若某个
            # 租户的配置项恰好也写了这个字段名（历史遗留或误操作），上面
            # 的 .copy() 会原样透传，让一个普通租户意外获得所有者视角的
            # 权限——强制覆盖为 False，确保这个字段的语义只能由代码本身
            # 赋予，不受外部配置内容左右（ci-gate review）。
            user_info["is_legacy"] = False

            logger.debug(f"多用户模式验证成功: {user_info.get('user_id')}")
            return user_info
        
        # 如果多用户配置不存在或令牌不匹配，检查单token回退模式
        fallback_token = self.fallback_config.get("api", {}).get("auth_token")
        if fallback_token and token == fallback_token:
            logger.debug("单token回退模式验证成功")
            return {
                "user_id": "legacy_user",
                "name": "Legacy User",
                "api_key": token,
                "wechat_webhook": self.fallback_config.get("wechat", {}).get("webhook"),
                "feishu_webhook": self.fallback_config.get("feishu", {}).get("webhook"),
                "enabled": True,
                "is_legacy": True  # 标记为回退模式用户
            }
        
        logger.warning(f"API令牌验证失败")
        return None
    
    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        """
        根据用户ID获取用户信息
        
        Args:
            user_id: 用户ID
            
        Returns:
            dict: 用户信息，如果用户不存在则返回None
        """
        for api_key, user_info in self._users_data.items():
            if user_info.get("user_id") == user_id:
                result = user_info.copy()
                result["api_key"] = api_key
                # 与 validate_token() 同一致性加固：is_legacy 只能由下方的
                # 单 token 回退分支赋予，不能被多用户配置里同名字段透传。
                result["is_legacy"] = False
                return result
        
        # 检查是否是回退模式用户
        if user_id == "legacy_user":
            fallback_token = self.fallback_config.get("api", {}).get("auth_token")
            if fallback_token:
                return {
                    "user_id": "legacy_user",
                    "name": "Legacy User",
                    "api_key": fallback_token,
                    "wechat_webhook": self.fallback_config.get("wechat", {}).get("webhook"),
                    "feishu_webhook": self.fallback_config.get("feishu", {}).get("webhook"),
                    "enabled": True,
                    "is_legacy": True
                }

        return None

    def get_user_webhook(self, token: str) -> Optional[str]:
        """
        获取用户的企业微信webhook地址
        
        Args:
            token: API令牌
            
        Returns:
            str: webhook地址，如果未配置则返回None
        """
        user_info = self.validate_token(token)
        if user_info:
            return user_info.get("wechat_webhook")
        return None
    
    def list_all_users(self) -> List[Dict[str, Any]]:
        """
        获取所有用户列表（不包含API密钥）
        
        Returns:
            list: 用户信息列表
        """
        users = []
        
        # 添加多用户配置中的用户
        for api_key, user_info in self._users_data.items():
            user_data = user_info.copy()
            user_data["api_key_masked"] = self._mask_api_key(api_key)
            users.append(user_data)
        
        # 添加回退模式用户（如果存在）
        fallback_token = self.fallback_config.get("api", {}).get("auth_token")
        if fallback_token and not self._users_data:  # 只有在没有多用户配置时才显示回退用户
            users.append({
                "user_id": "legacy_user",
                "name": "Legacy User",
                "api_key_masked": self._mask_api_key(fallback_token),
                "wechat_webhook": self.fallback_config.get("wechat", {}).get("webhook"),
                "feishu_webhook": self.fallback_config.get("feishu", {}).get("webhook"),
                "enabled": True,
                "is_legacy": True
            })
        
        return users
    
    def _mask_api_key(self, api_key: str) -> str:
        """
        对API密钥进行脱敏处理
        
        Args:
            api_key: 原始API密钥
            
        Returns:
            str: 脱敏后的API密钥
        """
        if not api_key or len(api_key) < 8:
            return "****"
        
        return f"{api_key[:4]}{'*' * (len(api_key) - 8)}{api_key[-4:]}"
    
    def check_permission(self, user_info: dict, permission: str) -> bool:
        """检查用户是否有指定权限

        legacy 单 token 用户默认拥有所有权限；
        多用户模式下检查 permissions 数组。

        Args:
            user_info: validate_token 返回的用户信息字典
            permission: 需要检查的权限名称（如 "recalibrate"）

        Returns:
            bool: 用户是否拥有该权限
        """
        if user_info.get("is_legacy"):
            return True
        permissions = user_info.get("permissions", [])
        return permission in permissions

    def is_multi_user_mode(self) -> bool:
        """
        检查是否处于多用户模式
        
        Returns:
            bool: True表示多用户模式，False表示单token回退模式
        """
        return len(self._users_data) > 0
    
    def get_user_count(self) -> int:
        """
        获取用户数量
        
        Returns:
            int: 用户数量
        """
        if self.is_multi_user_mode():
            return len(self._users_data)
        else:
            # 单token回退模式算作1个用户
            fallback_token = self.fallback_config.get("api", {}).get("auth_token")
            return 1 if fallback_token else 0


# 全局用户管理器实例
_user_manager = None
_user_manager_lock = threading.Lock()


def get_user_manager(fallback_config: Dict[str, Any] = None) -> UserManager:
    """
    获取全局用户管理器实例（单例模式）
    
    Args:
        fallback_config: 回退配置（仅在首次初始化时使用）
        
    Returns:
        UserManager: 用户管理器实例
    """
    global _user_manager
    
    if _user_manager is None:
        with _user_manager_lock:
            if _user_manager is None:
                _user_manager = UserManager(fallback_config=fallback_config)
    
    return _user_manager
