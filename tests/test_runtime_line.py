"""The line between the two runtimes, held on this repository's side.

The fleet runs two runtimes, the BaseCradle Harness and the Claude Code Harness. They
are separate products: neither one's code powers, configures or is a dependency of the
other, and every repository guards its own side in its own CI (`constitution.md` → The
Ecosystem, *Two runtimes, one router*; @origin, 2026-11-15). This module is that guard
for the BaseCradle Harness, and it fails, never warns, when the line is crossed:

- no requirement of the package or its extras names Claude (`pyproject.toml`, the
  direct requirements; a URL requirement is read whole);
- no string literal in a Python source file under `src/` or `scripts/` names the
  `claude` command or one of Claude Code's own files and settings.

It reads string literals, never comments or docstrings, so a sentence that mentions
`CLAUDE.md` is prose and a literal that names it is a crossing. Every word of a
literal is read, so a shell line that runs `claude` partway through is caught too. A
name assembled at runtime gets past it; the guard holds the line against a plain
crossing, not a disguised one.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIRS = (ROOT / "src", ROOT / "scripts")

# The `claude` command, by itself or at the end of a path, and the `claude-code`
# package and managed-settings directory.
_CLAUDE_COMMAND = re.compile(r"(?:.*[/\\])?claude(?:\.exe)?|.*claude-code.*")

# Claude Code's own files: its home and settings directory, its user config, its
# instruction files, and the variable that relocates them.
_CLAUDE_CODE_FILE = re.compile(
    r"(?:^|[/\\])\.claude(?:\.json)?(?:[/\\]|$)|(?:^|[/\\])CLAUDE(?:\.local)?\.md$"
    r"|CLAUDE_CONFIG_DIR"
)


def _requirements() -> dict[str, list[str]]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    found = {"dependencies": list(project.get("dependencies", []))}
    for extra, reqs in project.get("optional-dependencies", {}).items():
        found[f"extra {extra}"] = list(reqs)
    return found


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, owners) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _crossing(text: str) -> str | None:
    words = text.split()
    if any(_CLAUDE_COMMAND.fullmatch(word) for word in words):
        return "launches claude"
    if any(_CLAUDE_CODE_FILE.search(word) for word in words):
        return "names a Claude Code file"
    return None


def _crossings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    skip = _docstrings(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            why = _crossing(node.value)
            if why:
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}: {why}: {node.value!r}")
    return found


def test_no_dependency_on_claude_code() -> None:
    named = [
        f"{where}: {req}"
        for where, reqs in _requirements().items()
        for req in reqs
        if "claude" in req.lower()
    ]
    assert not named, "the BaseCradle Harness depends on Claude Code:\n" + "\n".join(named)


def test_no_source_file_launches_claude_or_reads_its_files() -> None:
    sources = sorted(p for d in SOURCE_DIRS for p in d.rglob("*.py"))
    assert sources, "the guard found no source to read"
    found = [line for path in sources for line in _crossings(path)]
    assert not found, "the BaseCradle Harness crosses into Claude Code:\n" + "\n".join(found)


def test_the_guard_sees_each_kind_of_crossing() -> None:
    # The guard is proven against the shapes it exists to catch, and against the
    # strings that look close and are not crossings.
    assert _crossing("claude") == "launches claude"
    assert _crossing("claude -p --output-format json") == "launches claude"
    assert _crossing("/usr/local/bin/claude") == "launches claude"
    assert _crossing("cd /srv/nova && claude -p hi") == "launches claude"
    assert _crossing("claude.exe") == "launches claude"
    assert _crossing("npx @anthropic-ai/claude-code") == "launches claude"
    assert _crossing("/etc/claude-code/managed-settings.json") == "launches claude"
    assert _crossing("CLAUDE_CONFIG_DIR") == "names a Claude Code file"
    assert _crossing("~/.claude/settings.json") == "names a Claude Code file"
    assert _crossing(".claude") == "names a Claude Code file"
    assert _crossing("/home/nova/.claude.json") == "names a Claude Code file"
    assert _crossing("CLAUDE.md") == "names a Claude Code file"
    assert _crossing("repo/CLAUDE.local.md") == "names a Claude Code file"
    assert _crossing("claude-sonnet-5-5") is None
    assert _crossing("anthropic") is None
    assert _crossing("Claude speaks one surface") is None
