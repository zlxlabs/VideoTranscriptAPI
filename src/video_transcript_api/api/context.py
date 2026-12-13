"""Application-owned runtime resources.

Safe import -> lifespan validates config -> RuntimeContext owns resources ->
shutdown releases them. Compatibility accessors below never construct resources
at module import; routes and services use lazy proxies until a lifespan is active.

Implementation modules (one-way dependency, no cycle: context -> runtime_context
-> runtime_shutdown -> config_validation / inflight_registry): config_
validation.py, inflight_registry.py, runtime_context.py, runtime_shutdown.py.
Every pre-split public and private symbol is re-exported below so the 35 src/
callers and all tests keep importing from this module unchanged.
WORKER_STOP_TIMEOUT_SECONDS / LLM_QUEUE_MAXSIZE / TASK_WALLCLOCK_EXCEEDED stay
defined here on purpose: tests rewrite them via monkeypatch.setattr(<this
module>, ...) and consumers read them dynamically at call time (see
runtime_context.RuntimeContext.__init__ and
runtime_shutdown._RuntimeShutdownMixin._new_shutdown_deadline).
"""

import asyncio
import concurrent.futures
import contextvars
import hashlib
import queue
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, TypeVar

from fastapi.templating import Jinja2Templates

from ..i18n import get_language, translate_catalog_text
from ..utils.logging import load_config, setup_logger
from ..utils.task_status import TaskStatus

from .config_validation import (
    ApiError,
    ConfigError,
    _WHITESPACE_PATTERN,
    _reject_unknown,
    _require_dict,
    _require_no_whitespace,
    _require_non_empty,
    _rehearse_llm_config,
    _rehearse_log_config,
    _rehearse_notification_config,
    _rehearse_set_default_config_types,
    _rehearse_ytdlp_config,
    _validate_users_json,
    install_api_error_handlers,
    load_and_validate_config,
    validate_config,
)
from .inflight_registry import _InflightTaskRegistry
from .runtime_context import RuntimeContext
from .runtime_shutdown import _retry_terminal_write_pending


def _default_deep_read_prompt(language: str) -> dict[str, str | bool]:
    """Build the built-in deep-read instruction in the configured site language."""
    return {
        "label": translate_catalog_text(
            language, "web.transcript.default_prompt_label"
        ),
        "template": translate_catalog_text(
            language, "prompt.deep_read.default_template", url="{url}"
        ),
        "builtin": True,
    }


def get_deep_read_prompt_presets(
    config: dict | None = None,
    *,
    warning_logger: Any | None = None,
) -> list[dict[str, str | bool]]:
    """Return valid deep-read prompt presets, falling back to the built-in preset."""
    if config is None:
        config = get_config()
    if warning_logger is None:
        warning_logger = get_logger()

    web_config = config.get("web") if isinstance(config, dict) else None
    configured_presets = (
        web_config.get("deep_read_prompts")
        if isinstance(web_config, dict)
        else None
    )
    if configured_presets is None:
        return [_default_deep_read_prompt(get_language())]
    if not isinstance(configured_presets, list):
        warning_logger.warning(
            "Invalid deep_read_prompt configuration skipped: deep_read_prompts must be an array"
        )
        return [_default_deep_read_prompt(get_language())]

    valid_presets: list[dict[str, str | bool]] = []
    for preset in configured_presets:
        if not isinstance(preset, dict):
            warning_logger.warning(
                "Invalid deep_read_prompt preset skipped: label and template must be non-empty strings"
            )
            continue
        label = preset.get("label")
        template = preset.get("template")
        if (
            not isinstance(label, str)
            or not label.strip()
            or not isinstance(template, str)
            or not template.strip()
        ):
            warning_logger.warning(
                "Invalid deep_read_prompt preset skipped: label and template must be non-empty strings"
            )
            continue
        if "{url}" not in template:
            warning_logger.warning(
                "Invalid deep_read_prompt preset skipped: template must contain {url}"
            )
            continue
        valid_presets.append({"label": label, "template": template})

    if not valid_presets:
        warning_logger.warning(
            "No valid deep_read_prompt presets configured; using default deep_read_prompt preset"
        )
        return [_default_deep_read_prompt(get_language())]
    return valid_presets


# 关闭流程的总预算上限(秒)——不是每个阶段各自独立的预算（本地 codex
# review 第 11 轮 N1 修复前的实际语义）。_stop_workers 的 producers/
# maintenance/llm 三段 wait_for、_shutdown_llm_owner 的线程 join、以及
# 关闭清算（_drain_non_terminal_tasks_on_shutdown -> CacheManager.
# drain_non_terminal_tasks_on_shutdown）总共最多五处有界等待，此前各自
# 独立拿满这同一个字面量 5——最坏情况下（每一段都真的等到超时）整个
# aclose()/close() 的总耗时可以累加到 ~25s，违反"关闭在
# WORKER_STOP_TIMEOUT_SECONDS 内有界返回"这条对外承诺的不变式（本地
# codex review 把常量 monkeypatch 成 0.05s、构造连续两段超时的场景实测
# 复现：两段耗时会累加，而不是共享同一份预算）。
#
# 修复：aclose()/close() 入口各自只调用一次 _new_shutdown_deadline() 算出
# 绝对 deadline（time.monotonic() + WORKER_STOP_TIMEOUT_SECONDS），随后
# 全部阶段都传入同一个 deadline，各自只消费
# _remaining_shutdown_budget(deadline) 算出的剩余预算——预算跨阶段累计
# 消耗、不重新充满，总耗时因此有界于单一份 WORKER_STOP_TIMEOUT_SECONDS，
# 不再是"阶段数 x 预算"。剩余预算耗尽为 0 时，各阶段的
# wait_for(..., timeout=0) / join(timeout=0) 会立即检查一次真实状态后
# 快速返回、不做无谓阻塞，返回值仍然反映真实状态（如
# _maintenance_confirmed_stopped 不会被硬编码为"未确认"，而是如实记录
# 这一次即时检查的结果）；清算阶段剩余预算为 0 时则整体跳过（连查询
# 非终态任务的 SELECT 都不发起），未清算的任务留给下一次启动的孤儿恢复
# 兜底（该兜底语义已存在，非本次改动新增）。
#
# 内部方法 (_stop_workers/_shutdown_llm_owner/_finish_close/
# _drain_non_terminal_tasks_on_shutdown) 的 deadline 参数默认 None：仅
# 服务于绕开 aclose()/close() 直接调用这些方法的单测（构造单一阶段场景），
# 退化为"这一次调用现算一个新 deadline"，等价于把整份预算单独给这一次
# 调用——真正的跨阶段累加只发生在 aclose()/close() 显式传入同一个
# deadline、贯穿多阶段调用的生产路径上。
# 2026-09-21 生产事故日志记录：13:04:22 API服务已关闭；13:04:27 ERROR
# 关闭预算已耗尽，跳过关闭清算，留给下次启动的孤儿恢复兜底。前段
# stop_background_owners + _stop_workers 的有界等待吃光了原 5s，导致正在
# LLM 摘要阶段的任务没有清算机会；因此将内部预算提高到 20s。
WORKER_STOP_TIMEOUT_SECONDS = 20.0


# LLM 队列容量上限（受理位，不是执行位——见 _InflightTaskRegistry 类文档
# 里"消费者立即 submit 给无界执行器"的背压绕过问题）。此前在
# RuntimeContext.start() 与 get_llm_queue() 的 legacy 单例分支各自硬编码
# 字面量 100，提成单一常量避免两处独立维护同一个容量数字将来悄悄漂移；
# 也是 _InflightTaskRegistry "llm" kind 的容量上限来源（本地 codex review
# 第 12 轮 P1）。
LLM_QUEUE_MAXSIZE = 100


TASK_WALLCLOCK_EXCEEDED = "TASK-WALLCLOCK-EXCEEDED"


_runtime_var: contextvars.ContextVar[RuntimeContext | None] = contextvars.ContextVar(
    "video_transcript_runtime", default=None
)
_active_runtimes: list[RuntimeContext] = []
_active_runtimes_lock = threading.Lock()


def register_active_runtime(runtime: RuntimeContext) -> None:
    """Register a started RuntimeContext for unbound background thread lookups."""
    with _active_runtimes_lock:
        if runtime in _active_runtimes:
            _active_runtimes.remove(runtime)
        _active_runtimes.append(runtime)


def unregister_active_runtime(runtime: RuntimeContext) -> None:
    """Unregister a closing RuntimeContext without disturbing other active runtimes."""
    with _active_runtimes_lock:
        if runtime in _active_runtimes:
            _active_runtimes.remove(runtime)


def bind_runtime(runtime: RuntimeContext):
    return _runtime_var.set(runtime)


def unbind_runtime(token) -> None:
    _runtime_var.reset(token)


def get_active_runtime() -> RuntimeContext | None:
    runtime = _runtime_var.get()
    if runtime is not None:
        return runtime
    with _active_runtimes_lock:
        for candidate in reversed(_active_runtimes):
            if not getattr(candidate, "closed", False):
                return candidate
    return None


def get_runtime() -> RuntimeContext:
    runtime = _runtime_var.get()
    if runtime is None:
        raise RuntimeError("RuntimeContext is not active; use the FastAPI lifespan")
    return runtime


_T = TypeVar("_T")


def run_with_runtime(
    runtime: RuntimeContext, function: Callable[..., _T], *args, **kwargs
) -> _T:
    """Run one worker entry with its owning application runtime bound."""
    token = _runtime_var.set(runtime)
    try:
        return function(*args, **kwargs)
    finally:
        _runtime_var.reset(token)


class _LazyResource:
    """Import-safe compatibility proxy for existing route/service globals.

    Deliberately does NOT subclass collections.abc.Mapping: Mapping injects
    mixin methods (get/keys/items/values/__contains__/__eq__/__ne__) directly
    onto this class, which take priority over __getattr__ in normal attribute
    lookup. Since this same proxy wraps non-dict resources too (queue.Queue,
    ThreadPoolExecutor, CacheManager, ...), a wrapped resource with its own
    same-named method -- e.g. queue.Queue.get() -- would silently resolve to
    Mapping.get(self, key, default=None) instead, breaking with a confusing
    TypeError the moment that method is called with the wrapped resource's
    own signature. Plain attribute/item access below already delegates
    everything (including .get()/.keys() for the dict-shaped `config` proxy)
    through __getattr__/__getitem__ to the real object, so no Mapping mixin
    is needed to keep dict-like proxies (e.g. `config = lazy_resource(get_config)`)
    working.
    """

    def __init__(self, accessor: Callable[[], Any]):
        object.__setattr__(self, "_accessor", accessor)

    def _value(self):
        return object.__getattribute__(self, "_accessor")()

    def __getattr__(self, name):
        # unittest.mock probes these attributes while patching. They describe
        # functions, not the proxied runtime object, and must not activate it.
        if name.startswith("__") or name == "_is_coroutine":
            raise AttributeError(name)
        return getattr(self._value(), name)

    def __setattr__(self, name, value):
        setattr(self._value(), name, value)

    def __delattr__(self, name):
        delattr(self._value(), name)

    def __getitem__(self, key):
        return self._value()[key]

    def __iter__(self):
        return iter(self._value())

    def __len__(self):
        return len(self._value())

    def __call__(self, *args, **kwargs):
        return self._value()(*args, **kwargs)


def lazy_resource(accessor: Callable[[], Any]):
    return _LazyResource(accessor)


def get_logger():
    runtime = _runtime_var.get()
    return runtime.logger if runtime else setup_logger("api_server", bootstrap=True)


def get_config():
    runtime = _runtime_var.get()
    return runtime.config if runtime else load_config()


def get_user_manager():
    runtime = _runtime_var.get()
    if runtime is None or getattr(runtime, "user_manager", None) is None:
        raise RuntimeError(
            "runtime_user_manager_unbound: RuntimeContext is not active; "
            "user_manager requires a started RuntimeContext"
        )
    return runtime.user_manager


def get_audit_logger():
    runtime = _runtime_var.get()
    if runtime:
        return runtime.audit_logger
    from ..utils.logging import get_audit_logger as legacy_get

    return legacy_get()


def get_usage_recorder():
    runtime = _runtime_var.get()
    if runtime:
        return runtime.usage_recorder
    from ..utils.logging.usage_recorder import get_usage_recorder as legacy_get

    return legacy_get()


def get_cache_manager():
    runtime = _runtime_var.get()
    if runtime:
        return runtime.cache_manager
    global _legacy_cache_manager
    if _legacy_cache_manager is None:
        from ..cache import CacheManager

        _legacy_cache_manager = CacheManager(get_config()["storage"]["cache_dir"])
    return _legacy_cache_manager


def get_temp_manager():
    runtime = _runtime_var.get()
    if runtime:
        return runtime.temp_manager
    from ..utils.tempfile_manager import get_shared_temp_manager

    return get_shared_temp_manager()


def get_workspace_dir() -> str:
    runtime = _runtime_var.get()
    return runtime.workspace_dir if runtime else get_config()["storage"]["workspace_dir"]


def get_terminology_db():
    runtime = _runtime_var.get()
    if runtime is not None and getattr(runtime, "terminology_db", None) is not None:
        return runtime.terminology_db
    from ..terminology import TerminologyDB

    return TerminologyDB()


def get_llm_coordinator():
    runtime = _runtime_var.get()
    if runtime:
        return runtime.llm_coordinator
    global _legacy_llm_coordinator
    if _legacy_llm_coordinator is None:
        from ..llm import LLMCoordinator

        config = get_config()
        _legacy_llm_coordinator = LLMCoordinator(
            config_dict=config,
            cache_dir=config["storage"]["cache_dir"],
            media_cache_manager=get_cache_manager(),
            usage_recorder=get_usage_recorder(),
            terminology_db=get_terminology_db(),
        )
    return _legacy_llm_coordinator


def get_task_queue() -> asyncio.Queue:
    runtime = _runtime_var.get()
    if runtime:
        return runtime.task_queue
    global _legacy_task_queue
    if _legacy_task_queue is None:
        _legacy_task_queue = asyncio.Queue(get_config()["concurrent"]["queue_size"])
    return _legacy_task_queue


def get_executor() -> concurrent.futures.ThreadPoolExecutor:
    runtime = _runtime_var.get()
    if runtime:
        return runtime.executor
    global _legacy_executor
    if _legacy_executor is None:
        _legacy_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=get_config()["concurrent"]["max_workers"]
        )
    return _legacy_executor


def get_llm_queue() -> queue.Queue:
    runtime = _runtime_var.get()
    if runtime:
        return runtime.llm_queue
    global _legacy_llm_queue
    if _legacy_llm_queue is None:
        from .services.fast_track import PrioritizedLLMQueue
        _legacy_llm_queue = PrioritizedLLMQueue(maxsize=LLM_QUEUE_MAXSIZE)
    return _legacy_llm_queue


# 未绑定 runtime 时 get_inflight_registry() 兜底实例的容量：不代表任何
# 真实生产语义（生产容量见 RuntimeContext.__init__），只需要大到不会被
# 正常测试/脚本用例意外撞到上限。
_FALLBACK_INFLIGHT_CAPACITY = 1000


def get_inflight_registry() -> _InflightTaskRegistry:
    """返回当前 RuntimeContext 的在途任务登记表；未绑定 runtime 时（测试
    直接调用路由函数、脚本绕开 create_app() 的 lifespan）每次返回一个全新
    的空登记表，不缓存为模块级单例——与 get_task_queue/get_llm_queue/
    get_executor 的"未绑定时懒建并缓存单例"约定刻意不同：那三者的身份
    （同一个 Queue/Executor 实例）需要跨调用保持一致，生产者/消费者才能
    真正协作；登记表在没有 runtime 的分支下不服务于任何真实的跨调用协作
    场景（没有 runtime 就没有真正在跑的后台 worker 去消费队列，"受理中+
    执行中"这个概念本就不成立）。若缓存成单例，会让互不相干的测试用例
    共享同一份登记状态——一个用例只验证"入队成功"、不模拟消费者跑完
    （因此永远不会触发 release）就会悄悄占用一个名额，拖累之后没有显式
    接管这个依赖的测试。每次返回全新空实例从根上避免这类跨用例状态泄漏；
    真实生产路径永远经由 create_app() 的 lifespan 绑定 runtime，走上面
    的 if 分支，返回进程内唯一、真正参与背压闭环的那一份。

    容量不取自 get_config()：未绑定 runtime 的分支本就不追求真实的生产
    容量语义（见上），刻意不读配置文件，避免这个纯粹为测试/脚本兜底的
    路径意外依赖一个在测试进程里未必存在、或未必是预期内容的配置文件。
    """
    runtime = _runtime_var.get()
    if runtime:
        return runtime.inflight_registry
    return _InflightTaskRegistry(
        {
            "transcription": _FALLBACK_INFLIGHT_CAPACITY,
            "llm": _FALLBACK_INFLIGHT_CAPACITY,
        }
    )


def get_llm_executor() -> concurrent.futures.ThreadPoolExecutor:
    runtime = _runtime_var.get()
    if runtime:
        return runtime.llm_executor
    global _legacy_llm_executor
    if _legacy_llm_executor is None:
        _legacy_llm_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=get_config()["concurrent"]["llm_max_workers"]
        )
    return _legacy_llm_executor


_legacy_cache_manager = None
_legacy_llm_coordinator = None
_legacy_task_queue = None
_legacy_executor = None
_legacy_llm_queue = None
_legacy_llm_executor = None


_task_locks: Dict[str, threading.Lock] = {}
_task_lock_refcounts: Dict[str, int] = {}
_task_locks_guard = threading.Lock()


@contextmanager
def task_lock(task_id: str | None):
    key = task_id or "default"
    with _task_locks_guard:
        lock = _task_locks.setdefault(key, threading.Lock())
        _task_lock_refcounts[key] = _task_lock_refcounts.get(key, 0) + 1
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _task_locks_guard:
            remaining = _task_lock_refcounts[key] - 1
            if remaining == 0:
                _task_lock_refcounts.pop(key, None)
                _task_locks.pop(key, None)
            else:
                _task_lock_refcounts[key] = remaining


def run_inflight_with_runtime(runtime, kind, task_id, work, *args):
    """Executor entry for both pipeline stages, after the executor's own queue."""
    runtime.inflight_registry.mark_started(kind, task_id)
    return run_with_runtime(runtime, work, *args)


def inflight_publication_lock(task_id: str):
    # Separate from the LLM task lock, which covers upstream calls as well.
    return task_lock(f"publish:{task_id}")


@contextmanager
def inflight_result_guard(cache_manager, task_id: str):
    with inflight_publication_lock(task_id):
        if _runtime_var.get() is not None:
            row = cache_manager.get_task_by_id(task_id)
            if row is None:
                raise RuntimeError(f"TASK-ROW-MISSING: publication rejected for {task_id}")
            if (
                row.get("status") == TaskStatus.FAILED
                and (row.get("error_message") or "").startswith(TASK_WALLCLOCK_EXCEEDED + ":")
            ):
                raise RuntimeError(f"{TASK_WALLCLOCK_EXCEEDED}: publication rejected for {task_id}")
        yield


def publish_inflight_result(cache_manager, task_id: str, publish, /, **kwargs):
    with inflight_result_guard(cache_manager, task_id):
        return publish(**kwargs)


def get_template_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "templates"


def compute_asset_version(static_dir: Path) -> str:
    """计算静态资源版本令牌：对目录下全部文件的相对路径与内容做合并
    sha256，取前 8 位十六进制。

    文件内容不变则令牌不变，不破坏既有缓存收益；任何文件增删或内容变化
    都会改变令牌，使模板里的 ``?v={{ asset_v }}`` URL 随之变化，穿透
    中间代理/浏览器持有的旧缓存。
    """
    hasher = hashlib.sha256()
    if static_dir.exists():
        for path in sorted(static_dir.rglob("*")):
            if not path.is_file():
                continue
            hasher.update(str(path.relative_to(static_dir)).encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()[:8]


def get_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(get_template_dir()))
    # 启动时（模块加载、进程内一次）计算资产版本令牌并注入模板全局上下文，
    # 模板以 ``?v={{ asset_v }}`` 引用静态资源实现缓存指纹。
    templates.env.globals["asset_v"] = compute_asset_version(get_static_dir())
    return templates


def get_static_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "static"
