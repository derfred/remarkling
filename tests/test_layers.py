"""The packages build on each other in one direction. A module may import its own package and those
listed for it, and nothing above."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "inkbridge"

# The modules outside a package that any may use.
BASE = {"config", "errors", "logs"}
MAY_IMPORT = {
    "config": set(), "errors": set(), "logs": set(),
    "document": set(),  # files and pixels only
    "store": BASE,
    "tablet": BASE | {"document", "store"},
    "push": BASE | {"document", "store", "tablet"},
    "reading": BASE | {"document", "store", "tablet"},
    "bridge": BASE | {"store", "tablet", "push", "reading"},
    "server": BASE | {"bridge", "document", "push", "reading", "store", "tablet"},
    "poller": BASE | {"bridge"},
    "cli": BASE | {"bridge", "poller", "push", "server", "tablet"},
}


def imports(path: Path) -> set[str]:
    """The top-level names under inkbridge that a module imports, anywhere in it."""
    package = path.relative_to(ROOT.parent).parent.parts
    out = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            full = [*base, *(node.module or "").split(".")] if node.module else list(base)
            for name in [full] if len(full) > 1 else [[*full, a.name] for a in node.names]:
                if name[0] == "inkbridge":
                    out.add(name[1])
        elif isinstance(node, ast.Import):
            out |= {a.name.split(".")[1] for a in node.names if a.name.startswith("inkbridge.")}
    return out


@pytest.mark.parametrize("path", sorted(ROOT.rglob("*.py")), ids=lambda p: str(p.relative_to(ROOT)))
def test_imports_go_down(path):
    part = path.relative_to(ROOT).parts[0].removesuffix(".py")
    if part == "__init__":
        return
    assert part in MAY_IMPORT, f"say in MAY_IMPORT where {part} belongs"
    assert imports(path) <= MAY_IMPORT[part] | {part}


def test_the_check_sees_imports():
    assert imports(ROOT / "bridge.py") == {"config", "errors", "store", "tablet", "push", "reading"}
