"""Static dependency evidence for conservative CI selection."""

from __future__ import annotations

import ast
import re
from pathlib import PurePosixPath

DB = {"sqlalchemy", "asyncpg", "alembic"}
DYNAMIC = {"__import__", "import_module", "entry_points", "load_module", "exec", "eval"}


def risky(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name.startswith("importlib") for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("importlib"):
            return True
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in DYNAMIC or name == "load":
                return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.search(
                r"\b(SELECT|INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE)\s", node.value, re.I
            ):
                return True
            if re.search(r"\b[a-zA-Z_]\w*(?:\.\w+)+:\w+", node.value):
                return True
    return False


def module_name(path: str) -> str:
    name = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return name.removesuffix(".__init__")


def graph(sources: dict[str, str]) -> tuple[set[str], set[str]]:
    """Return DB-connected paths and uncertain paths; never import project code."""
    modules = {module_name(path): path for path in sources}
    edges: dict[str, set[str]] = {path: set() for path in sources}
    seeds: set[str] = set()
    uncertain: set[str] = set()
    for path, source in sources.items():
        try:
            tree = ast.parse(source)
        except SyntaxError:
            uncertain.add(path)
            continue
        if risky(tree):
            uncertain.add(path)
        package = module_name(path).split(".")
        if PurePosixPath(path).name != "__init__.py":
            package.pop()
        for node in ast.walk(tree):
            imports: list[str] = []
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = node.module or ""
                if node.level:
                    if node.level > len(package) + 1:
                        uncertain.add(path)
                        continue
                    prefix = ".".join(package[: len(package) - node.level + 1] + [prefix]).strip(
                        "."
                    )
                imports = [prefix]
                imports += [f"{prefix}.{alias.name}" for alias in node.names]
            for name in imports:
                if name.split(".")[0] in DB:
                    seeds.add(path)
                target = name
                while target and target not in modules:
                    target = target.rpartition(".")[0]
                if target:
                    edges[path].add(modules[target])
                elif name.startswith(("hmt_crypto", "tests", "tools")):
                    uncertain.add(path)
                else:
                    # Flat shared test helpers are imported through pytest's path.
                    matches = [p for p in sources if PurePosixPath(p).stem == name]
                    if len(matches) == 1:
                        edges[path].add(matches[0])
                    elif len(matches) > 1:
                        uncertain.add(path)
    # Undirected closure conservatively includes dependencies and importers.
    connected = set(seeds)
    while True:
        previous = set(connected)
        for path, targets in edges.items():
            if path in connected or targets & connected:
                connected.add(path)
                connected.update(targets)
        if previous == connected:
            break
    return connected, uncertain
