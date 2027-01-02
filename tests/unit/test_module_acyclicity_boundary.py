"""Enforce module acyclicity and exact-ratchet dependency freezes.

Uses stdlib AST parsing (top-level and in-function imports, skipping
verified ``if TYPE_CHECKING:`` bodies), models Python cross-package parent
``__init__.py`` initialization edges, and runs Tarjan's SCC algorithm with:
- zero cycles outside ``video_transcript_api.api``,
- exact-ratchet freezes for the legacy full-package SCC (members and edges),
- exact-ratchet freeze for ``api.services -> api.routes`` reverse imports, and
- exact-ratchet freeze for ``utils -> non-utils`` upward imports.

The same runtime AST traversal forbids imports of ``importlib``, ``builtins``,
``runpy`` and their submodules, and name or attribute references to
``__import__`` or ``__builtins__``. This guards against accidental bypass of the
static import graph, not adversarial reflection via ``sys.modules``,
``eval``/``exec``, or ``__loader__``.
"""

import ast
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

import pytest

Edge = Tuple[str, str]
DynamicImportHit = Tuple[str, int, str]

PROTECTED_ROOT_PACKAGES = ("i18n", "utils", "cache", "llm")
API_SERVICES_PACKAGE = "video_transcript_api.api.services"
API_ROUTES_PACKAGE = "video_transcript_api.api.routes"
UTILS_PACKAGE = "video_transcript_api.utils"
FORBIDDEN_DYNAMIC_IMPORT_MODULES = frozenset({"importlib", "builtins", "runpy"})
FORBIDDEN_DYNAMIC_IMPORT_NAMES = frozenset({"__import__", "__builtins__"})

# Legacy SCC snapshot exported from build_import_graph (exact ratchet).
FROZEN_API_CYCLE_MODULES: FrozenSet[str] = frozenset(
    {
        "video_transcript_api.api",
        "video_transcript_api.api.a7s",
        "video_transcript_api.api.app",
        "video_transcript_api.api.context",
        "video_transcript_api.api.routes",
        "video_transcript_api.api.routes.audit",
        "video_transcript_api.api.routes.health",
        "video_transcript_api.api.routes.metadata",
        "video_transcript_api.api.routes.search",
        "video_transcript_api.api.routes.task_convergence",
        "video_transcript_api.api.routes.task_status_view",
        "video_transcript_api.api.routes.tasks",
        "video_transcript_api.api.routes.uploads",
        "video_transcript_api.api.routes.users",
        "video_transcript_api.api.routes.views",
        "video_transcript_api.api.runtime_context",
        "video_transcript_api.api.runtime_shutdown",
        "video_transcript_api.api.server",
        "video_transcript_api.api.services",
        "video_transcript_api.api.services.audio_admission",
        "video_transcript_api.api.services.llm_handoff",
        "video_transcript_api.api.services.llm_notes",
        "video_transcript_api.api.services.llm_ops",
        "video_transcript_api.api.services.llm_persistence",
        "video_transcript_api.api.services.llm_presentation",
        "video_transcript_api.api.services.media_metadata",
        "video_transcript_api.api.services.metadata_editor",
        "video_transcript_api.api.services.search",
        "video_transcript_api.api.services.speaker_refresh",
        "video_transcript_api.api.services.terminal_status",
        "video_transcript_api.api.services.transcription",
        "video_transcript_api.api.services.transcription_asr_runner",
        "video_transcript_api.api.services.transcription_cache_hit",
        "video_transcript_api.api.services.transcription_youtube_fast_path",
        "video_transcript_api.api.services.view_token_resolver",
        "video_transcript_api.utils.rendering.home_page",
    }
)

FROZEN_API_CYCLE_EDGES: FrozenSet[Edge] = frozenset(
    {
        ("video_transcript_api.api", "video_transcript_api.api.server"),
        ("video_transcript_api.api.a7s", "video_transcript_api.api.context"),
        ("video_transcript_api.api.app", "video_transcript_api.api.a7s"),
        ("video_transcript_api.api.app", "video_transcript_api.api.context"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.health"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.metadata"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.search"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.tasks"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.uploads"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.users"),
        ("video_transcript_api.api.app", "video_transcript_api.api.routes.views"),
        ("video_transcript_api.api.app", "video_transcript_api.api.services"),
        ("video_transcript_api.api.app", "video_transcript_api.api.services.terminal_status"),
        ("video_transcript_api.api.app", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.context", "video_transcript_api.api.runtime_context"),
        ("video_transcript_api.api.context", "video_transcript_api.api.runtime_shutdown"),
        ("video_transcript_api.api.routes", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.routes", "video_transcript_api.api.routes.tasks"),
        ("video_transcript_api.api.routes", "video_transcript_api.api.routes.users"),
        ("video_transcript_api.api.routes", "video_transcript_api.api.routes.views"),
        ("video_transcript_api.api.routes.audit", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.audit", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.audit", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.audit", "video_transcript_api.api.services.view_token_resolver"),
        ("video_transcript_api.api.routes.health", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.services.metadata_editor"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.metadata", "video_transcript_api.api.services.view_token_resolver"),
        ("video_transcript_api.api.routes.search", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.search", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.routes.search", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.search", "video_transcript_api.api.services.search"),
        ("video_transcript_api.api.routes.search", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.task_convergence", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.task_convergence", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.task_convergence", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.task_status_view", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.task_status_view", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.task_status_view", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.routes"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.routes.task_convergence"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.routes.task_status_view"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.services.terminal_status"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.tasks", "video_transcript_api.api.services.view_token_resolver"),
        ("video_transcript_api.api.routes.uploads", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.uploads", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.uploads", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.users", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.users", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.users", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.routes.views", "video_transcript_api.api.a7s"),
        ("video_transcript_api.api.routes.views", "video_transcript_api.api.context"),
        ("video_transcript_api.api.routes.views", "video_transcript_api.api.services"),
        ("video_transcript_api.api.routes.views", "video_transcript_api.api.services.view_token_resolver"),
        ("video_transcript_api.api.routes.views", "video_transcript_api.utils.rendering.home_page"),
        ("video_transcript_api.api.runtime_context", "video_transcript_api.api"),
        ("video_transcript_api.api.runtime_context", "video_transcript_api.api.context"),
        ("video_transcript_api.api.runtime_context", "video_transcript_api.api.runtime_shutdown"),
        ("video_transcript_api.api.runtime_shutdown", "video_transcript_api.api"),
        ("video_transcript_api.api.runtime_shutdown", "video_transcript_api.api.context"),
        ("video_transcript_api.api.runtime_shutdown", "video_transcript_api.api.services"),
        ("video_transcript_api.api.runtime_shutdown", "video_transcript_api.api.services.terminal_status"),
        ("video_transcript_api.api.server", "video_transcript_api.api.app"),
        ("video_transcript_api.api.server", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.audio_admission", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.audio_admission", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.llm_handoff", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.llm_handoff", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.llm_notes", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.llm_notes", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.llm_notes", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.llm_notes", "video_transcript_api.api.services.llm_presentation"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.llm_handoff"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.llm_notes"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.llm_persistence"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.llm_presentation"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.speaker_refresh"),
        ("video_transcript_api.api.services.llm_ops", "video_transcript_api.api.services.terminal_status"),
        ("video_transcript_api.api.services.llm_persistence", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.llm_persistence", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.llm_presentation", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.llm_presentation", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.media_metadata", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.media_metadata", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.media_metadata", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.metadata_editor", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.search", "video_transcript_api.api.routes"),
        ("video_transcript_api.api.services.search", "video_transcript_api.api.routes.audit"),
        ("video_transcript_api.api.services.search", "video_transcript_api.api.services.view_token_resolver"),
        ("video_transcript_api.api.services.speaker_refresh", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.speaker_refresh", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.terminal_status", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.terminal_status", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.audio_admission"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.llm_handoff"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.media_metadata"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.terminal_status"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.transcription_asr_runner"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.transcription_cache_hit"),
        ("video_transcript_api.api.services.transcription", "video_transcript_api.api.services.transcription_youtube_fast_path"),
        ("video_transcript_api.api.services.transcription_asr_runner", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.transcription_asr_runner", "video_transcript_api.api.runtime_context"),
        ("video_transcript_api.api.services.transcription_asr_runner", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.transcription_asr_runner", "video_transcript_api.api.services.audio_admission"),
        ("video_transcript_api.api.services.transcription_asr_runner", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.transcription_cache_hit", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.transcription_cache_hit", "video_transcript_api.api.services.audio_admission"),
        ("video_transcript_api.api.services.transcription_cache_hit", "video_transcript_api.api.services.llm_ops"),
        ("video_transcript_api.api.services.transcription_cache_hit", "video_transcript_api.api.services.media_metadata"),
        ("video_transcript_api.api.services.transcription_cache_hit", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.context"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.runtime_context"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.services"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.services.audio_admission"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.services.media_metadata"),
        ("video_transcript_api.api.services.transcription_youtube_fast_path", "video_transcript_api.api.services.transcription"),
        ("video_transcript_api.api.services.view_token_resolver", "video_transcript_api.api.context"),
        ("video_transcript_api.utils.rendering.home_page", "video_transcript_api.api"),
        ("video_transcript_api.utils.rendering.home_page", "video_transcript_api.api.a7s"),
    }
)

# Includes the parent __init__.py edge added by build_import_graph for routes.audit.
FROZEN_SERVICES_TO_ROUTES_EDGES: FrozenSet[Edge] = frozenset(
    {
        ("video_transcript_api.api.services.search", "video_transcript_api.api.routes"),
        ("video_transcript_api.api.services.search", "video_transcript_api.api.routes.audit"),
    }
)

# All runtime utils -> non-utils edges exported from build_import_graph (shrink-only).
FROZEN_UTILS_UPWARD_EDGES: FrozenSet[Edge] = frozenset(
    {
        ("video_transcript_api.utils.llm_status", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.llm_status", "video_transcript_api.transcriber"),
        ("video_transcript_api.utils.llm_status", "video_transcript_api.transcriber.funasr_client"),
        ("video_transcript_api.utils.notifications.formatting", "video_transcript_api.risk_control"),
        ("video_transcript_api.utils.notifications.wechat", "video_transcript_api.risk_control"),
        ("video_transcript_api.utils.rendering.dialog_renderer", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.rendering.home_page", "video_transcript_api.api"),
        ("video_transcript_api.utils.rendering.home_page", "video_transcript_api.api.a7s"),
        ("video_transcript_api.utils.rendering.home_page", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.rendering.i18n_jinja", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm.processors"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm.processors.share_card_processor"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm.prompts"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm.prompts.schemas"),
        ("video_transcript_api.utils.rendering.og_card", "video_transcript_api.llm.prompts.schemas.share_card"),
        ("video_transcript_api.utils.rendering.speaker_level_badge", "video_transcript_api.i18n"),
        ("video_transcript_api.utils.rendering.speaker_roster", "video_transcript_api.i18n"),
    }
)


def _module_name_for(path: Path, src_root: Path) -> str:
    rel = path.relative_to(src_root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _collect_type_checking_bindings(tree: ast.Module) -> tuple[Set[str], Set[str]]:
    """Collect module-level ``typing`` and ``TYPE_CHECKING`` import bindings.

    Fail-closed: any non-typing import or rebinding/shadowing of a collected
    name anywhere in the module removes it from the allowlist so the guard is
    scanned instead of silently skipped.
    """
    typing_aliases: Set[str] = set()
    type_checking_names: Set[str] = set()
    typing_import_nodes: Set[ast.AST] = set()
    type_checking_import_nodes: Set[ast.AST] = set()

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "typing":
                    typing_aliases.add(alias.asname or alias.name)
                    typing_import_nodes.add(alias)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level == 0 and stmt.module == "typing":
                for alias in stmt.names:
                    if alias.name == "TYPE_CHECKING":
                        type_checking_names.add(alias.asname or alias.name)
                        type_checking_import_nodes.add(alias)

    if not typing_aliases and not type_checking_names:
        return set(), set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            typing_aliases.discard(node.id)
            type_checking_names.discard(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            typing_aliases.discard(node.name)
            type_checking_names.discard(node.name)
        elif isinstance(node, ast.arg):
            typing_aliases.discard(node.arg)
            type_checking_names.discard(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            typing_aliases.discard(node.name)
            type_checking_names.discard(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            typing_aliases.discard(node.name)
            type_checking_names.discard(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            typing_aliases.discard(node.rest)
            type_checking_names.discard(node.rest)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias not in typing_import_nodes:
                    typing_aliases.discard(bound)
                if alias not in type_checking_import_nodes:
                    type_checking_names.discard(bound)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if alias not in typing_import_nodes:
                    typing_aliases.discard(bound)
                if alias not in type_checking_import_nodes:
                    type_checking_names.discard(bound)

    return typing_aliases, type_checking_names


def _is_type_checking_guard(
    test: ast.expr,
    typing_aliases: Set[str],
    type_checking_names: Set[str],
) -> bool:
    if isinstance(test, ast.Name) and test.id in type_checking_names:
        return True
    if (
        isinstance(test, ast.Attribute)
        and isinstance(test.value, ast.Name)
        and test.value.id in typing_aliases
        and test.attr == "TYPE_CHECKING"
    ):
        return True
    return False


def _iter_runtime_nodes(
    node: ast.AST,
    typing_aliases: Set[str],
    type_checking_names: Set[str],
) -> Iterator[ast.AST]:
    """Yield AST nodes outside verified ``if TYPE_CHECKING:`` bodies."""
    if isinstance(node, ast.If) and _is_type_checking_guard(
        node.test, typing_aliases, type_checking_names
    ):
        for else_stmt in node.orelse:
            yield from _iter_runtime_nodes(
                else_stmt, typing_aliases, type_checking_names
            )
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _iter_runtime_nodes(child, typing_aliases, type_checking_names)


def _iter_runtime_import_nodes(
    node: ast.AST,
    typing_aliases: Set[str],
    type_checking_names: Set[str],
) -> Iterator[ast.stmt]:
    """Yield runtime Import/ImportFrom nodes, skipping verified TYPE_CHECKING."""
    for child in _iter_runtime_nodes(node, typing_aliases, type_checking_names):
        if isinstance(child, (ast.Import, ast.ImportFrom)):
            yield child


def _add_edge_with_ancestors(
    adjacency: Dict[str, Set[str]],
    modules: Dict[str, Path],
    mod: str,
    target: str,
) -> None:
    """Record ``mod -> target`` plus cross-package ancestor ``__init__`` edges."""
    if target not in modules or target == mod:
        return
    adjacency[mod].add(target)

    # Importing a submodule from outside its package first executes every
    # ancestor package's __init__.py that has not already been entered.
    parts = target.split(".")
    for idx in range(1, len(parts)):
        ancestor = ".".join(parts[:idx])
        if ancestor in modules and ancestor != mod and not mod.startswith(ancestor + "."):
            adjacency[mod].add(ancestor)


def collect_modules(
    package_dir: Path,
    src_root: Path,
    *,
    exclude_prefixes: Iterable[str] = (),
) -> Dict[str, Path]:
    """Map dotted module names to source paths under ``package_dir``."""
    excluded = tuple(exclude_prefixes)
    modules: Dict[str, Path] = {}
    for path in sorted(package_dir.rglob("*.py")):
        name = _module_name_for(path, src_root)
        if any(name == prefix or name.startswith(prefix + ".") for prefix in excluded):
            continue
        modules[name] = path
    return modules


def build_import_graph(modules: Dict[str, Path]) -> Dict[str, Set[str]]:
    """Build directed runtime module import edges including parent-package init."""
    adjacency: Dict[str, Set[str]] = {name: set() for name in modules}

    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        is_pkg = path.name == "__init__.py"
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]

        typing_aliases, type_checking_names = _collect_type_checking_bindings(tree)
        for node in _iter_runtime_import_nodes(tree, typing_aliases, type_checking_names):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    for idx in range(len(parts), 0, -1):
                        candidate = ".".join(parts[:idx])
                        if candidate in modules:
                            _add_edge_with_ancestors(adjacency, modules, mod, candidate)
                            break
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    if up > len(pkg_parts):
                        continue
                    base_parts = pkg_parts[: len(pkg_parts) - up]
                else:
                    base_parts = []
                if node.module:
                    base_parts = base_parts + node.module.split(".")
                base = ".".join(base_parts)

                # Relative "from . import x" loads the base package root first.
                if not node.module:
                    _add_edge_with_ancestors(adjacency, modules, mod, base)

                for alias in node.names:
                    full = f"{base}.{alias.name}" if base else alias.name
                    if alias.name != "*" and full in modules:
                        _add_edge_with_ancestors(adjacency, modules, mod, full)
                    else:
                        _add_edge_with_ancestors(adjacency, modules, mod, base)

    return adjacency


def find_module_sccs(adjacency: Dict[str, Set[str]]) -> List[List[str]]:
    """Return all non-trivial strongly connected components (size > 1)."""
    index = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    sccs: List[List[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for neighbor in sorted(adjacency.get(node, ())):
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])

        if lowlink[node] == indices[node]:
            component: List[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                sccs.append(sorted(component))

    for node in sorted(adjacency):
        if node not in indices:
            strongconnect(node)

    return sorted(sccs)


def scan_package_cycles(
    package_dir: Path,
    src_root: Path,
    *,
    exclude_prefixes: Iterable[str] = (),
) -> List[List[str]]:
    """Convenience wrapper returning all non-trivial SCCs under ``package_dir``."""
    modules = collect_modules(package_dir, src_root, exclude_prefixes=exclude_prefixes)
    return find_module_sccs(build_import_graph(modules))


def _is_in_package(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def extract_scc_members_and_edges(
    adjacency: Dict[str, Set[str]],
) -> Tuple[Set[str], Set[Edge]]:
    """Return the union of non-trivial SCC members and their internal edges."""
    members: Set[str] = set()
    edges: Set[Edge] = set()
    for component in find_module_sccs(adjacency):
        comp_set = set(component)
        members.update(comp_set)
        for src in comp_set:
            for dst in adjacency.get(src, ()):
                if dst in comp_set:
                    edges.add((src, dst))
    return members, edges


def extract_cross_package_edges(
    adjacency: Dict[str, Set[str]],
    src_prefix: str,
    *,
    dst_prefix: Optional[str] = None,
    exclude_dst_prefix: Optional[str] = None,
) -> Set[Edge]:
    """Return directed edges from ``src_prefix`` matching destination filters."""
    matched: Set[Edge] = set()
    for src, targets in adjacency.items():
        if not _is_in_package(src, src_prefix):
            continue
        for dst in targets:
            if dst_prefix is not None and not _is_in_package(dst, dst_prefix):
                continue
            if exclude_dst_prefix is not None and _is_in_package(dst, exclude_dst_prefix):
                continue
            matched.add((src, dst))
    return matched


def find_dynamic_imports(modules: Dict[str, Path]) -> List[DynamicImportHit]:
    """Find forbidden loader imports and name/attribute references in runtime AST."""
    hits: List[DynamicImportHit] = []
    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        typing_aliases, type_checking_names = _collect_type_checking_bindings(tree)
        for node in _iter_runtime_nodes(tree, typing_aliases, type_checking_names):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".", 1)[0] in FORBIDDEN_DYNAMIC_IMPORT_MODULES:
                        hits.append((mod, node.lineno, alias.name))
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module
                and node.module.split(".", 1)[0] in FORBIDDEN_DYNAMIC_IMPORT_MODULES
            ):
                hits.append((mod, node.lineno, node.module))
            elif isinstance(node, ast.Name) and node.id in FORBIDDEN_DYNAMIC_IMPORT_NAMES:
                hits.append((mod, node.lineno, node.id))
            elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_DYNAMIC_IMPORT_NAMES:
                hits.append((mod, node.lineno, node.attr))
    return sorted(hits)


def _assert_scc_within_freeze(
    adjacency: Dict[str, Set[str]],
    frozen_modules: FrozenSet[str],
    frozen_edges: FrozenSet[Edge],
) -> None:
    actual_modules, actual_edges = extract_scc_members_and_edges(adjacency)
    new_modules = sorted(actual_modules - frozen_modules)
    new_edges = sorted(actual_edges - frozen_edges)
    stale_modules = sorted(frozen_modules - actual_modules)
    stale_edges = sorted(frozen_edges - actual_edges)
    details: List[str] = []
    if new_modules:
        details.append(f"new SCC modules: {new_modules}")
    if new_edges:
        details.append(f"new SCC edges: {new_edges}")
    if stale_modules:
        details.append(
            "stale frozen SCC modules removed from codebase; "
            f"shrink FROZEN_API_CYCLE_* to lock in the reduction: {stale_modules}"
        )
    if stale_edges:
        details.append(
            "stale frozen SCC edges removed from codebase; "
            f"shrink FROZEN_API_CYCLE_* to lock in the reduction: {stale_edges}"
        )
    if details:
        raise AssertionError(
            "full-package import cycle freeze mismatch; " + "; ".join(details)
        )


def _assert_edges_within_freeze(
    actual_edges: Set[Edge],
    frozen_edges: FrozenSet[Edge],
    label: str,
) -> None:
    new_edges = sorted(actual_edges - frozen_edges)
    stale_edges = sorted(frozen_edges - actual_edges)
    details: List[str] = []
    if new_edges:
        details.append(f"new edges: {new_edges}")
    if stale_edges:
        details.append(
            "stale frozen edges removed from codebase; "
            f"shrink the frozen constant to lock in the reduction: {stale_edges}"
        )
    if details:
        raise AssertionError(f"{label} freeze mismatch; " + "; ".join(details))


def _assert_frozen_entries_valid(
    modules: Dict[str, Path],
    frozen_cycle_modules: FrozenSet[str],
    frozen_cycle_edges: FrozenSet[Edge],
    frozen_services_to_routes_edges: FrozenSet[Edge],
    frozen_utils_upward_edges: FrozenSet[Edge],
    *,
    services_prefix: str = API_SERVICES_PACKAGE,
    routes_prefix: str = API_ROUTES_PACKAGE,
    utils_prefix: str = UTILS_PACKAGE,
) -> None:
    """Reject misspelled, deleted-module, or out-of-scope freeze entries.

    Validates module existence and layer scope independently from the exact
    ratchet comparisons in ``_assert_scc_within_freeze`` and
    ``_assert_edges_within_freeze``.
    """
    missing_cycle_modules = sorted(m for m in frozen_cycle_modules if m not in modules)
    if missing_cycle_modules:
        raise AssertionError(
            f"FROZEN_API_CYCLE_MODULES contains unknown modules: {missing_cycle_modules}"
        )

    invalid_cycle_edges = sorted(
        (src, dst)
        for src, dst in frozen_cycle_edges
        if src not in modules
        or dst not in modules
        or src == dst
        or src not in frozen_cycle_modules
        or dst not in frozen_cycle_modules
    )
    if invalid_cycle_edges:
        raise AssertionError(
            f"FROZEN_API_CYCLE_EDGES contains invalid entries: {invalid_cycle_edges}"
        )

    invalid_s2r_edges = sorted(
        (src, dst)
        for src, dst in frozen_services_to_routes_edges
        if src not in modules
        or dst not in modules
        or not _is_in_package(src, services_prefix)
        or not _is_in_package(dst, routes_prefix)
    )
    if invalid_s2r_edges:
        raise AssertionError(
            "FROZEN_SERVICES_TO_ROUTES_EDGES contains invalid entries: "
            f"{invalid_s2r_edges}"
        )

    invalid_utils_edges = sorted(
        (src, dst)
        for src, dst in frozen_utils_upward_edges
        if src not in modules
        or dst not in modules
        or not _is_in_package(src, utils_prefix)
        or _is_in_package(dst, utils_prefix)
    )
    if invalid_utils_edges:
        raise AssertionError(
            f"FROZEN_UTILS_UPWARD_EDGES contains invalid entries: {invalid_utils_edges}"
        )


def _load_full_repo_graph() -> Tuple[Dict[str, Path], Dict[str, Set[str]]]:
    repo_root = Path(__file__).resolve().parents[2]
    src_root = repo_root / "src"
    package_dir = src_root / "video_transcript_api"
    modules = collect_modules(package_dir, src_root)
    return modules, build_import_graph(modules)


def test_non_api_modules_are_acyclic() -> None:
    """Assert zero runtime module cycles across all non-api modules."""
    repo_root = Path(__file__).resolve().parents[2]
    src_root = repo_root / "src"
    package_dir = src_root / "video_transcript_api"

    modules = collect_modules(
        package_dir,
        src_root,
        exclude_prefixes=("video_transcript_api.api",),
    )
    for root_pkg in PROTECTED_ROOT_PACKAGES:
        prefix = f"video_transcript_api.{root_pkg}"
        assert any(
            name == prefix or name.startswith(prefix + ".") for name in modules
        ), f"expected protected package {prefix} to be scanned"

    sccs = find_module_sccs(build_import_graph(modules))
    assert not sccs, f"module import cycles detected: {sccs}"


def test_find_cycles_catches_in_function_reverse_import(tmp_path: Path) -> None:
    """A reverse import hidden inside a function body must still be reported."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("from .b import VALUE\n", encoding="utf-8")
    (pkg / "b.py").write_text(
        "VALUE = 1\n\ndef helper():\n    from .a import VALUE as OTHER\n    return OTHER\n",
        encoding="utf-8",
    )

    sccs = scan_package_cycles(pkg, tmp_path)
    assert sccs == [["pkg.a", "pkg.b"]]


def test_find_cycles_catches_relative_package_root_cycle(tmp_path: Path) -> None:
    """Relative 'from . import sub' inside a child module creates a root edge."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .mod import run\n", encoding="utf-8")
    (pkg / "helper.py").write_text("ANSWER = 42\n", encoding="utf-8")
    (pkg / "mod.py").write_text(
        "def run():\n    from . import helper\n    return helper.ANSWER\n",
        encoding="utf-8",
    )

    sccs = scan_package_cycles(pkg, tmp_path)
    assert sccs == [["pkg", "pkg.mod"]]


def test_find_cycles_catches_parent_package_init_cycle(tmp_path: Path) -> None:
    """Cross-package import of a leaf module pulls in its parent __init__.py."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .mid import RUN\n", encoding="utf-8")
    (pkg / "leaf.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "mid.py").write_text("from other import USE\nRUN = USE\n", encoding="utf-8")
    (tmp_path / "other.py").write_text(
        "def f():\n    from pkg.leaf import VALUE\n    return VALUE\nUSE = f\n",
        encoding="utf-8",
    )

    sccs = scan_package_cycles(tmp_path, tmp_path)
    assert sccs == [["other", "pkg", "pkg.mid"]]


def test_find_cycles_skips_type_checking_imports(tmp_path: Path) -> None:
    """Verified typing.TYPE_CHECKING guards must not create false cycles."""
    pkg = tmp_path / "tc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "import typing as t\n"
        "if TYPE_CHECKING:\n"
        "    from .b import Helper\n"
        "if t.TYPE_CHECKING:\n"
        "    from .c import Other\n"
        "class Owner:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("from .a import Owner\nclass Helper: pass\n", encoding="utf-8")
    (pkg / "c.py").write_text("from .a import Owner\nclass Other: pass\n", encoding="utf-8")

    assert scan_package_cycles(pkg, tmp_path) == []


def test_find_cycles_catches_non_typing_type_checking_attribute(tmp_path: Path) -> None:
    """Arbitrary obj.TYPE_CHECKING attributes must NOT be skipped."""
    pkg = tmp_path / "attr_tc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cfg.py").write_text("TYPE_CHECKING = True\n", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from . import cfg\n"
        "if cfg.TYPE_CHECKING:\n"
        "    from .b import VALUE\n"
        "OWNER = 1\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("from .a import OWNER\nVALUE = OWNER\n", encoding="utf-8")

    assert scan_package_cycles(pkg, tmp_path) == [["attr_tc.a", "attr_tc.b"]]


def test_find_cycles_catches_unbound_or_rebound_type_checking_name(tmp_path: Path) -> None:
    """Unimported or rebound TYPE_CHECKING names must NOT be skipped."""
    pkg = tmp_path / "rebind_tc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text(
        "TYPE_CHECKING = True\n"
        "if TYPE_CHECKING:\n"
        "    from .b import VAL_B\n"
        "OWNER_A = 1\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("from .a import OWNER_A\nVAL_B = OWNER_A\n", encoding="utf-8")
    (pkg / "c.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "TYPE_CHECKING = True\n"
        "if TYPE_CHECKING:\n"
        "    from .d import VAL_D\n"
        "OWNER_C = 1\n",
        encoding="utf-8",
    )
    (pkg / "d.py").write_text("from .c import OWNER_C\nVAL_D = OWNER_C\n", encoding="utf-8")

    assert scan_package_cycles(pkg, tmp_path) == [
        ["rebind_tc.a", "rebind_tc.b"],
        ["rebind_tc.c", "rebind_tc.d"],
    ]


def test_find_cycles_catches_rebound_typing_alias(tmp_path: Path) -> None:
    """Rebound typing aliases must NOT be treated as typing.TYPE_CHECKING."""
    pkg = tmp_path / "rebind_typing"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cfg.py").write_text("TYPE_CHECKING = True\n", encoding="utf-8")
    (pkg / "a.py").write_text(
        "import typing as t\n"
        "from . import cfg\n"
        "t = cfg\n"
        "if t.TYPE_CHECKING:\n"
        "    from .b import VAL\n"
        "OWNER = 1\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("from .a import OWNER\nVAL = OWNER\n", encoding="utf-8")

    assert scan_package_cycles(pkg, tmp_path) == [["rebind_typing.a", "rebind_typing.b"]]


def test_find_cycles_resolves_parent_relative_and_absolute_imports(tmp_path: Path) -> None:
    """Verify multi-level relative imports and dotted absolute imports."""
    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (root / "other.py").write_text("import root.sub.leaf\nVAL = 1\n", encoding="utf-8")
    (sub / "leaf.py").write_text(
        "def get():\n    from ..other import VAL\n    return VAL\n",
        encoding="utf-8",
    )

    sccs = scan_package_cycles(root, tmp_path)
    assert sccs == [["root.other", "root.sub.leaf"]]


def test_find_cycles_accepts_acyclic_dag(tmp_path: Path) -> None:
    """A strict one-way DAG must report no cycles."""
    pkg = tmp_path / "dag"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .top import entry\n", encoding="utf-8")
    (pkg / "leaf.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "top.py").write_text("from .leaf import VALUE\nentry = VALUE\n", encoding="utf-8")

    assert scan_package_cycles(pkg, tmp_path) == []


def test_full_package_cycles_do_not_grow() -> None:
    """Freeze legacy SCC modules and internal edges across the full package."""
    modules, adjacency = _load_full_repo_graph()
    assert any(
        _is_in_package(name, "video_transcript_api.api") for name in modules
    ), "expected video_transcript_api.api to be scanned"
    _assert_scc_within_freeze(
        adjacency,
        FROZEN_API_CYCLE_MODULES,
        FROZEN_API_CYCLE_EDGES,
    )


def test_api_services_do_not_add_routes_imports() -> None:
    """Freeze reverse runtime imports from api.services to api.routes."""
    modules, adjacency = _load_full_repo_graph()
    assert any(_is_in_package(name, API_SERVICES_PACKAGE) for name in modules)
    assert any(_is_in_package(name, API_ROUTES_PACKAGE) for name in modules)
    actual = extract_cross_package_edges(
        adjacency,
        API_SERVICES_PACKAGE,
        dst_prefix=API_ROUTES_PACKAGE,
    )
    _assert_edges_within_freeze(
        actual,
        FROZEN_SERVICES_TO_ROUTES_EDGES,
        "api.services -> api.routes",
    )


def test_utils_do_not_add_upward_imports() -> None:
    """Freeze upward runtime imports from utils to non-utils packages."""
    modules, adjacency = _load_full_repo_graph()
    assert any(_is_in_package(name, UTILS_PACKAGE) for name in modules)
    actual = extract_cross_package_edges(
        adjacency,
        UTILS_PACKAGE,
        exclude_dst_prefix=UTILS_PACKAGE,
    )
    _assert_edges_within_freeze(
        actual,
        FROZEN_UTILS_UPWARD_EDGES,
        "utils -> non-utils",
    )


def test_frozen_dependency_entries_reference_existing_modules() -> None:
    """Prevent typos or out-of-scope entries in dependency freeze constants."""
    modules, _ = _load_full_repo_graph()
    _assert_frozen_entries_valid(
        modules,
        FROZEN_API_CYCLE_MODULES,
        FROZEN_API_CYCLE_EDGES,
        FROZEN_SERVICES_TO_ROUTES_EDGES,
        FROZEN_UTILS_UPWARD_EDGES,
    )


def test_cycle_freeze_rejects_new_module_pulled_into_scc(tmp_path: Path) -> None:
    """Pulling a new module into an existing SCC must fail the freeze check."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("from .c import VALUE\n", encoding="utf-8")
    (pkg / "b.py").write_text("from .a import VALUE\n", encoding="utf-8")
    (pkg / "c.py").write_text("from .b import VALUE\n", encoding="utf-8")

    adjacency = build_import_graph(collect_modules(pkg, tmp_path))
    frozen_modules = frozenset({"pkg.a", "pkg.b"})
    frozen_edges = frozenset({("pkg.a", "pkg.b"), ("pkg.b", "pkg.a")})
    with pytest.raises(AssertionError, match=r"new SCC modules: \['pkg\.c'\]"):
        _assert_scc_within_freeze(adjacency, frozen_modules, frozen_edges)


def test_cycle_freeze_rejects_new_in_function_edge_inside_existing_scc(
    tmp_path: Path,
) -> None:
    """A new lazy edge inside an existing SCC must fail even with zero new modules."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from .b import VAL_B\n"
        "VAL_A = VAL_B\n"
        "def lazy():\n"
        "    from .c import VAL_C\n"
        "    return VAL_C\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("from .c import VAL_C\nVAL_B = VAL_C\n", encoding="utf-8")
    (pkg / "c.py").write_text("from .a import VAL_A\nVAL_C = VAL_A\n", encoding="utf-8")

    adjacency = build_import_graph(collect_modules(pkg, tmp_path))
    frozen_modules = frozenset({"pkg.a", "pkg.b", "pkg.c"})
    frozen_edges = frozenset(
        {("pkg.a", "pkg.b"), ("pkg.b", "pkg.c"), ("pkg.c", "pkg.a")}
    )
    with pytest.raises(AssertionError) as exc_info:
        _assert_scc_within_freeze(adjacency, frozen_modules, frozen_edges)
    message = str(exc_info.value)
    assert "new SCC modules" not in message
    assert "('pkg.a', 'pkg.c')" in message


def test_cycle_freeze_allows_removing_existing_edge(tmp_path: Path) -> None:
    """Removing a frozen SCC edge requires shrinking and blocks reintroduction."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("from .b import VAL_B\nVAL_A = VAL_B\n", encoding="utf-8")
    (pkg / "b.py").write_text("from .c import VAL_C\nVAL_B = VAL_C\n", encoding="utf-8")
    (pkg / "c.py").write_text("VAL_C = 1\n", encoding="utf-8")

    adjacency = build_import_graph(collect_modules(pkg, tmp_path))
    frozen_modules = frozenset({"pkg.a", "pkg.b", "pkg.c"})
    frozen_edges = frozenset(
        {
            ("pkg.a", "pkg.b"),
            ("pkg.b", "pkg.c"),
            ("pkg.c", "pkg.a"),
            ("pkg.a", "pkg.c"),
        }
    )
    with pytest.raises(AssertionError) as exc_info:
        _assert_scc_within_freeze(adjacency, frozen_modules, frozen_edges)
    message = str(exc_info.value)
    assert "stale frozen SCC modules removed from codebase" in message
    assert "stale frozen SCC edges removed from codebase" in message
    assert "shrink FROZEN_API_CYCLE_* to lock in the reduction" in message

    shrunk_modules: FrozenSet[str] = frozenset()
    shrunk_edges: FrozenSet[Edge] = frozenset()
    _assert_scc_within_freeze(adjacency, shrunk_modules, shrunk_edges)

    (pkg / "c.py").write_text("from .a import VAL_A\nVAL_C = VAL_A\n", encoding="utf-8")
    reintroduced_adj = build_import_graph(collect_modules(pkg, tmp_path))
    with pytest.raises(AssertionError) as reintro_exc:
        _assert_scc_within_freeze(reintroduced_adj, shrunk_modules, shrunk_edges)
    assert "new SCC edges" in str(reintro_exc.value)
    assert "('pkg.c', 'pkg.a')" in str(reintro_exc.value)


def test_services_to_routes_freeze_rejects_new_import_and_allows_shrinking(
    tmp_path: Path,
) -> None:
    """New or reintroduced services -> routes edges fail; shrinking locks them out."""
    pkg = tmp_path / "pkg"
    services = pkg / "api" / "services"
    routes = pkg / "api" / "routes"
    services.mkdir(parents=True)
    routes.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "api" / "__init__.py").write_text("", encoding="utf-8")
    (services / "__init__.py").write_text("", encoding="utf-8")
    (routes / "__init__.py").write_text("", encoding="utf-8")
    (routes / "audit.py").write_text("AUDIT = 1\n", encoding="utf-8")
    (routes / "views.py").write_text("VIEW = 1\n", encoding="utf-8")
    (services / "search.py").write_text(
        "def run():\n    from ..routes.views import VIEW\n    return VIEW\n",
        encoding="utf-8",
    )

    modules = collect_modules(pkg, tmp_path)
    adjacency = build_import_graph(modules)
    actual = extract_cross_package_edges(adjacency, "pkg.api.services", dst_prefix="pkg.api.routes")
    frozen = frozenset(
        {
            ("pkg.api.services.search", "pkg.api.routes"),
            ("pkg.api.services.search", "pkg.api.routes.audit"),
        }
    )
    with pytest.raises(AssertionError, match=r"\('pkg\.api\.services\.search', 'pkg\.api\.routes\.views'\)"):
        _assert_edges_within_freeze(actual, frozen, "api.services -> api.routes")

    (services / "search.py").write_text("VALUE = 1\n", encoding="utf-8")
    shrunk_actual = extract_cross_package_edges(
        build_import_graph(collect_modules(pkg, tmp_path)), "pkg.api.services", dst_prefix="pkg.api.routes"
    )
    with pytest.raises(AssertionError) as stale_exc:
        _assert_edges_within_freeze(shrunk_actual, frozen, "api.services -> api.routes")
    stale_message = str(stale_exc.value)
    assert "stale frozen edges removed from codebase" in stale_message
    assert "shrink the frozen constant to lock in the reduction" in stale_message

    shrunk_frozen: FrozenSet[Edge] = frozenset()
    _assert_edges_within_freeze(shrunk_actual, shrunk_frozen, "api.services -> api.routes")
    _assert_frozen_entries_valid(
        modules, frozenset(), frozenset(), shrunk_frozen, frozenset(),
        services_prefix="pkg.api.services", routes_prefix="pkg.api.routes", utils_prefix="pkg.utils",
    )

    (services / "search.py").write_text(
        "def run():\n    from ..routes.audit import AUDIT\n    return AUDIT\n", encoding="utf-8"
    )
    reintroduced_actual = extract_cross_package_edges(
        build_import_graph(collect_modules(pkg, tmp_path)), "pkg.api.services", dst_prefix="pkg.api.routes"
    )
    with pytest.raises(AssertionError, match=r"new edges: .*\('pkg\.api\.services\.search', 'pkg\.api\.routes\.audit'\)"):
        _assert_edges_within_freeze(reintroduced_actual, shrunk_frozen, "api.services -> api.routes")


@pytest.mark.parametrize("target_pkg", ["api", "llm", "transcriber"])
def test_utils_upward_freeze_rejects_new_business_import(tmp_path: Path, target_pkg: str) -> None:
    """Any new utils -> business-layer lazy import must fail the freeze check."""
    pkg = tmp_path / "pkg"
    utils = pkg / "utils"
    business = pkg / target_pkg
    utils.mkdir(parents=True)
    business.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (utils / "__init__.py").write_text("", encoding="utf-8")
    (business / "__init__.py").write_text("", encoding="utf-8")
    (business / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (utils / "helper.py").write_text(
        f"def use():\n    from ..{target_pkg}.mod import VALUE\n    return VALUE\n", encoding="utf-8"
    )

    adjacency = build_import_graph(collect_modules(pkg, tmp_path))
    actual = extract_cross_package_edges(adjacency, "pkg.utils", exclude_dst_prefix="pkg.utils")
    with pytest.raises(AssertionError) as exc_info:
        _assert_edges_within_freeze(actual, frozenset(), "utils -> non-utils")
    assert f"('pkg.utils.helper', 'pkg.{target_pkg}.mod')" in str(exc_info.value)


def test_frozen_entry_validation_rejects_dead_or_out_of_scope_entries(
    tmp_path: Path,
) -> None:
    """Dead module names or mis-scoped edges in freeze sets must fail."""
    pkg = tmp_path / "pkg"
    services = pkg / "api" / "services"
    routes = pkg / "api" / "routes"
    utils = pkg / "utils"
    services.mkdir(parents=True)
    routes.mkdir(parents=True)
    utils.mkdir(parents=True)
    for init_dir in (pkg, pkg / "api", services, routes, utils):
        (init_dir / "__init__.py").write_text("", encoding="utf-8")
    (services / "svc.py").write_text("", encoding="utf-8")
    (routes / "rt.py").write_text("", encoding="utf-8")
    (utils / "u1.py").write_text("", encoding="utf-8")
    (utils / "u2.py").write_text("", encoding="utf-8")
    modules = collect_modules(pkg, tmp_path)
    prefixes = {
        "services_prefix": "pkg.api.services",
        "routes_prefix": "pkg.api.routes",
        "utils_prefix": "pkg.utils",
    }

    with pytest.raises(AssertionError, match="FROZEN_API_CYCLE_MODULES"):
        _assert_frozen_entries_valid(
            modules,
            frozenset({"pkg.api.services.missing"}),
            frozenset(),
            frozenset(),
            frozenset(),
            **prefixes,
        )

    with pytest.raises(AssertionError, match="FROZEN_API_CYCLE_EDGES"):
        _assert_frozen_entries_valid(
            modules,
            frozenset({"pkg.api.services.svc"}),
            frozenset({("pkg.api.services.svc", "pkg.api.routes.rt")}),
            frozenset(),
            frozenset(),
            **prefixes,
        )

    with pytest.raises(AssertionError, match="FROZEN_SERVICES_TO_ROUTES_EDGES"):
        _assert_frozen_entries_valid(
            modules,
            frozenset(),
            frozenset(),
            frozenset({("pkg.api.routes.rt", "pkg.api.services.svc")}),
            frozenset(),
            **prefixes,
        )

    with pytest.raises(AssertionError, match="FROZEN_UTILS_UPWARD_EDGES"):
        _assert_frozen_entries_valid(
            modules,
            frozenset(),
            frozenset(),
            frozenset(),
            frozenset({("pkg.utils.u1", "pkg.utils.u2")}),
            **prefixes,
        )


def test_runtime_source_has_no_forbidden_loader_syntax() -> None:
    modules, _ = _load_full_repo_graph()
    hits = find_dynamic_imports(modules)
    assert hits == [], f"forbidden runtime loader syntax (module, line, name): {hits}"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import importlib", [(1, "importlib")]),
        ("import importlib as il", [(1, "importlib")]),
        ("import importlib.util as iu", [(1, "importlib.util")]),
        ("import importlib.metadata", [(1, "importlib.metadata")]),
        ("from importlib.resources import files", [(1, "importlib.resources")]),
        ("from importlib import import_module as im", [(1, "importlib")]),
        ("from importlib import *", [(1, "importlib")]),
        ("import builtins as b", [(1, "builtins")]),
        ("from builtins import __import__ as bi", [(1, "builtins")]),
        ("import runpy", [(1, "runpy")]),
        ("from runpy import run_path", [(1, "runpy")]),
        ('__import__("pkg")', [(1, "__import__")]),
        ("a, b = __import__, 1", [(1, "__import__")]),
        ("fn = __import__\nfn('pkg')", [(1, "__import__")]),
        ('__builtins__["__import__"]', [(1, "__builtins__")]),
        ("obj.__builtins__", [(1, "__builtins__")]),
        ("obj.__import__", [(1, "__import__")]),
        (
            "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import importlib",
            [(3, "importlib")],
        ),
        (
            "def load():\n    import importlib as il\n    loader = il.import_module\n"
            "    loader('pkg')\n    getattr(il, 'import_module')('pkg')\n"
            "def call_helper(il):\n    return il.import_module('pkg')",
            [(2, "importlib")],
        ),
        (
            "def local():\n    from helper import __import__\n"
            "def load():\n    return __import__('pkg')",
            [(4, "__import__")],
        ),
    ],
)
def test_find_dynamic_imports_rejects_runtime_loader_syntax(
    tmp_path: Path,
    source: str,
    expected: List[Tuple[int, str]],
) -> None:
    path = tmp_path / "example.py"
    path.write_text(source, encoding="utf-8")
    assert find_dynamic_imports({"pkg.example": path}) == [
        ("pkg.example", line, name) for line, name in expected
    ]


@pytest.mark.parametrize(
    "source",
    [
        'def import_module(x):\n    return x\nimport_module("a")',
        "from .helper import import_module, spec_from_file_location\n"
        "import_module('x')\nspec_from_file_location('x', 'y')",
        "def run(helper, obj):\n    helper.load('pkg.target')\n"
        "    return obj.import_module('not_importlib')",
        'message = ("importlib", "__import__")',
        "from .importlib import util\nfrom . import runpy",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import importlib\n"
        "    importlib.import_module('pkg.typing_only')\n    __import__('pkg.typing_only')",
    ],
)
def test_find_dynamic_imports_allows_other_syntax(tmp_path: Path, source: str) -> None:
    path = tmp_path / "example.py"
    path.write_text(source, encoding="utf-8")
    assert find_dynamic_imports({"pkg.example": path}) == []


def test_nested_type_checking_elif_and_else_if_are_skipped(tmp_path: Path) -> None:
    """Nested elif/else TYPE_CHECKING blocks must be skipped; real else is scanned."""
    pkg = tmp_path / "nested_tc"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "b.py").write_text("VAL = 1\n", encoding="utf-8")
    (pkg / "typing_only.py").write_text("VAL = 1\n", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from .typing_only import VAL\n"
        "    import importlib\n"
        "elif TYPE_CHECKING:\n"
        "    from .typing_only import VAL\n"
        "    __import__('t2')\n"
        "else:\n"
        "    if TYPE_CHECKING:\n"
        "        from .typing_only import VAL\n"
        "        import importlib.util\n"
        "    else:\n"
        "        from .b import VAL\n"
        "        __import__('runtime_hit')\n",
        encoding="utf-8",
    )
    modules = collect_modules(pkg, tmp_path)
    assert build_import_graph(modules)["nested_tc.a"] == {"nested_tc.b"}
    assert find_dynamic_imports(modules) == [("nested_tc.a", 14, "__import__")]

    (pkg / "only_nested.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from .b import VAL\n"
        "elif TYPE_CHECKING:\n"
        "    from .b import VAL\n"
        "    import importlib\n"
        "else:\n"
        "    if TYPE_CHECKING:\n"
        "        from .b import VAL\n"
        "        __import__('t3')\n",
        encoding="utf-8",
    )
    modules = collect_modules(pkg, tmp_path)
    assert build_import_graph(modules)["nested_tc.only_nested"] == set()
    assert find_dynamic_imports(modules) == [("nested_tc.a", 14, "__import__")]
