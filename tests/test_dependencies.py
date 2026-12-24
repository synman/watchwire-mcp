"""The manifests, the imports and the README's Dependencies section must agree. No network."""

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Import name to package name, where the two differ.
PACKAGE = {}
# Imported, but on no package index. The README must still name each one.
NOT_ON_AN_INDEX = {"vault_secrets", "node_whisper"}
# Declared, but never imported: a plugin, or a fallback another package loads.
# pyyaml: the mcp 2.x skills extension imports it; this package never imports yaml itself.
NOT_IMPORTED = {"pyyaml"}


# Directories that hold no code of this repository, skipped when the tree is walked.
NOT_OURS = {"build", "dist", "node_modules", "__pycache__", "venv"}


def tracked_python():
    """The tracked Python files. A copy with no .git, such as a shipped tree, is walked instead."""
    listed = []
    if (ROOT / ".git").exists():
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "*.py"], capture_output=True, text=True, check=True
        ).stdout.split()
    if not listed:
        walked = [path.relative_to(ROOT) for path in sorted(ROOT.rglob("*.py"))]
        listed = [str(p) for p in walked if not any(part in NOT_OURS or part.startswith(".") for part in p.parts[:-1])]
    assert len(listed) > 5
    return [Path(name) for name in listed if (ROOT / name).exists()]


def own_names(files):
    """Names this repository answers for. A module inside a package counts only through its package:
    pkg/adapters/mcp.py must not hide an import of the real mcp."""
    paths = set(files) | {parent for path in files for parent in path.parents if parent.name}
    return {path.stem for path in paths if not (ROOT / path.parent / "__init__.py").exists()}


def outside_imports():
    files = tracked_python()
    own = own_names(files)
    found = {}
    for path in files:
        if "tests" in path.parts or path.name.startswith(("test_", "conftest")):
            continue
        for node in ast.walk(ast.parse((ROOT / path).read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                if top not in own and top not in sys.stdlib_module_names:
                    found.setdefault(PACKAGE.get(top, top).lower(), str(path))
    return found


def names_in(lines):
    found = (re.match(r"[A-Za-z][\w.-]*", line.strip()) for line in lines)
    return {match.group().lower().replace("_", "-") for match in found if match}


def manifests():
    project = (ROOT / "pyproject.toml").read_text()
    block = re.search(r"^dependencies = \[(.*?)\]$", project, re.M | re.S).group(1)
    return {"pyproject.toml": names_in(re.findall(r'"([^"]+)"', block))}


def test_every_import_is_declared_in_every_manifest():
    wanted = {name: path for name, path in outside_imports().items() if name not in NOT_ON_AN_INDEX}
    assert wanted
    for manifest, declared in manifests().items():
        missing = {name: path for name, path in wanted.items() if name.replace("_", "-") not in declared}
        assert missing == {}, f"imported but not in {manifest}"


def test_nothing_is_declared_that_is_not_used():
    used = {name.replace("_", "-") for name in outside_imports()} | NOT_IMPORTED
    for manifest, declared in manifests().items():
        assert declared - used == set(), f"in {manifest} but never imported"


def test_the_readme_lists_every_dependency():
    section = (ROOT / "README.md").read_text().split("\n## Dependencies\n")[1].split("\n## ")[0].lower()
    named = {name.replace("_", "-") for name in re.findall(r"`([\w-]+)", section)}
    wanted = set().union(*manifests().values()) | {name.replace("_", "-") for name in NOT_ON_AN_INDEX}
    assert wanted - named == set()
