"""Plugin hook manifest and freshness hook behavior."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT_VAR = "${CLAUDE_PLUGIN_ROOT}"
HOOK_SCRIPT = ROOT / "hooks" / "check_docs_freshness.py"


def _commands() -> list[str]:
    """Return hook commands without surrounding quotes."""
    manifest = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    return [
        hook["command"].strip('"')
        for groups in manifest["hooks"].values()
        for group in groups
        for hook in group["hooks"]
        if hook["type"] == "command"
    ]


def test_hooks_manifest_lists_shipped_scripts():
    commands = _commands()
    shipped = sorted(p.name for p in (ROOT / "hooks").glob("*.py"))
    assert shipped
    script_names = []
    for cmd in commands:
        rel = cmd.split(f"{PLUGIN_ROOT_VAR}/", 1)[1].strip('"')
        script_names.append(Path(rel).name)
    assert sorted(script_names) == shipped


def test_every_hook_command_points_at_an_existing_script():
    for command in _commands():
        assert not command.startswith(f"{PLUGIN_ROOT_VAR}/hooks/"), (
            f"Hook command must invoke interpreter (cross-platform): {command}"
        )
        assert f"{PLUGIN_ROOT_VAR}/hooks/" in command
        rel = command.split(f"{PLUGIN_ROOT_VAR}/", 1)[1].strip('"')
        script = ROOT / rel
        assert script.is_file(), command


def _create_docs_db(db_path: Path, *, tier: int, last_indexed_at: int | None) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE libraries (id TEXT PRIMARY KEY, tier INTEGER, last_indexed_at INTEGER)"
        )
        conn.execute(
            "INSERT INTO libraries (id, tier, last_indexed_at) VALUES (?, ?, ?)",
            ("httpx", tier, last_indexed_at),
        )
        conn.commit()


def test_freshness_hook_silent_when_db_missing(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "N24Q02M_HOME": str(tmp_path / "n24"),
    }
    env.pop("WET_DOCS_DB_PATH", None)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""


def test_freshness_hook_warns_when_tier1_stale_under_n24q02m_home(tmp_path):
    n24_home = tmp_path / "n24"
    _create_docs_db(
        n24_home / "wet" / "docs.db",
        tier=1,
        last_indexed_at=int(time.time()) - (10 * 24 * 60 * 60),
    )
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "N24Q02M_HOME": str(n24_home),
    }
    env.pop("WET_DOCS_DB_PATH", None)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "Tier 1 libraries are >7 days stale" in proc.stderr


def test_freshness_hook_silent_when_fresh(tmp_path):
    db_path = tmp_path / "docs.db"
    _create_docs_db(db_path, tier=1, last_indexed_at=int(time.time()))
    env = {**os.environ, "WET_DOCS_DB_PATH": str(db_path)}
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""


def test_wet_and_server_imports_defer_crawl4ai():
    code = (
        "import sys, wet; "
        "assert 'wet.server' not in sys.modules; "
        "assert 'crawl4ai' not in sys.modules; "
        "import wet.server; "
        "assert 'crawl4ai' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
