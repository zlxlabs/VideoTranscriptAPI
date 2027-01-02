"""Enforce acyclic module dependencies outside the legacy api package.

Uses stdlib AST parsing (top-level and in-function imports, skipping
``if TYPE_CHECKING:`` blocks), models Python cross-package parent
``__init__.py`` initialization edges, and runs Tarjan's SCC algorithm with
zero ignore entries.
"""

import ast
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Set

PROTECTED_ROOT_PACKAGES = ("i18n", "utils", "cache", "llm")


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


def _iter_runtime_import_nodes(
    node: ast.AST,
    typing_aliases: Set[str],
    type_checking_names: Set[str],
) -> Iterator[ast.stmt]:
    """Yield runtime Import/ImportFrom nodes, skipping verified TYPE_CHECKING."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.If) and _is_type_checking_guard(
            child.test, typing_aliases, type_checking_names
        ):
            for else_stmt in child.orelse:
                if isinstance(else_stmt, (ast.Import, ast.ImportFrom)):
                    yield else_stmt
                else:
                    yield from _iter_runtime_import_nodes(
                        else_stmt, typing_aliases, type_checking_names
                    )
            continue
        if isinstance(child, (ast.Import, ast.ImportFrom)):
            yield child
        else:
            yield from _iter_runtime_import_nodes(
                child, typing_aliases, type_checking_names
            )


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
