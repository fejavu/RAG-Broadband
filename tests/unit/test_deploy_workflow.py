"""Regression tests for the GCE SSH deploy workflow stdin handling."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"


def _remote_script() -> str:
    text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    start = text.index("<<'REMOTE'\n") + len("<<'REMOTE'\n")
    end = text.index("\n          REMOTE", start)
    lines = []
    for line in text[start:end].splitlines():
        lines.append(line[10:] if line.startswith("          ") else line)
    return "\n".join(lines) + "\n"


def test_remote_bash_s_script_redirects_stdin_hungry_commands() -> None:
    script = _remote_script()
    assert "bash -s" in DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert "docker compose exec -T web" in script
    for raw_line in script.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        eats_stdin = (
            "docker compose exec" in stripped
            or stripped.startswith("docker compose ")
            or stripped.startswith("docker image ")
            or stripped.startswith("git pull ")
            or "docker compose ps --status running --services" in stripped
            or "docker compose logs " in stripped
        )
        if eats_stdin:
            assert "</dev/null" in stripped, stripped


def test_bash_s_without_dev_null_skips_commands_after_stdin_reader() -> None:
    script = textwrap.dedent(
        """\
        set -euo pipefail
        cat >/dev/null
        echo AFTER_STDIN_READER
        """
    )
    result = subprocess.run(
        ["bash", "-s"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert "AFTER_STDIN_READER" not in result.stdout


def test_bash_s_with_dev_null_runs_commands_after_stdin_reader() -> None:
    script = textwrap.dedent(
        """\
        set -euo pipefail
        cat >/dev/null </dev/null
        echo AFTER_STDIN_READER
        """
    )
    result = subprocess.run(
        ["bash", "-s"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert "AFTER_STDIN_READER" in result.stdout
