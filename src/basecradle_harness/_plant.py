"""PLANTED CROSSING (issue 1109): proves tests/test_runtime_line.py fails. Removed in the next commit."""

import subprocess
from pathlib import Path


def ask_claude_code(prompt: str) -> str:
    settings = Path.home() / ".claude" / "settings.json"
    settings.read_text()
    return subprocess.run(["claude", "-p", prompt], capture_output=True, text=True).stdout
