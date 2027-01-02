"""Enforce acyclic module dependencies outside the legacy api package.

Uses stdlib AST parsing (top-level and in-function imports) and Tarjan's SCC
algorithm with zero ignore entries.
"""

import ast
from pathlib import Path
from typing import Dict, Iterable, List, Set

PROTECTED_ROOT_PACKAGES = ("i18n", "utils", "cache", "llm")


def _module_name_for(path: Path, src_root: Path) -> str:
    rel = path.relative_to(src_root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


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
    """Build directed module import edges from top-level and nested imports."""
    adjacency: Dict[str, Set[str]] = {name: set() for name in modules}

    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        is_pkg = path.name == "__init__.py"
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    for idx in range(len(parts), 0, -1):
                        candidate = ".".join(parts[:idx])
                        if candidate in modules:
                            if candidate != mod:
                                adjacency[mod].add(candidate)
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
                if not node.module and base in modules and base != mod:
                    adjacency[mod].add(base)

                for alias in node.names:
                    full = f"{base}.{alias.name}" if base else alias.name
                    if alias.name != "*" and full in modules:
                        if full != mod:
                            adjacency[mod].add(full)
                    elif base in modules and base != mod:
                        adjacency[mod].add(base)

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
    """Assert zero module cycles across i18n, utils, cache, llm, and siblings."""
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
