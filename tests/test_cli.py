"""Tests for the de-hosted ``wet`` CLI control plane (wet.cli).

The old mcp_core build_cli mount is gone: bare ``wet`` prints help (rc 0),
subcommands run one-shot operator actions, and unknown subcommands fail with
argparse's exit 2. Auth google / logout / sync are deleted surface and are no
longer exercised. No network or model calls — server spawn, hull
settings, DocsDB and reembed/warmup are mocked.
"""

import argparse
import io
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from wet import cli

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _hs(port: int = 8802, host: str = "127.0.0.1") -> SimpleNamespace:
    """Minimal stand-in for runtime.hull_settings() ([server] table)."""
    return SimpleNamespace(
        server=SimpleNamespace(host=host, port=port, users_file=None)
    )


@pytest.fixture
def locks_dir(tmp_path, monkeypatch):
    """Redirect the LifecycleLock scan dir into the test tmp tree."""
    d = tmp_path / "locks"
    d.mkdir()
    monkeypatch.setattr(cli, "LOCKS_DIR", d)
    return d


def _write_lock(locks_dir, port: int = 8802, pid: int = 4242):
    lock = locks_dir / f"wet-{port}.lock"
    lock.write_text(f"{pid}\n{port}\ntok\n2026-09-26T00:00:00\n", encoding="utf-8")
    return lock


# ---------------------------------------------------------------------------
# bare invocation / unknown subcommand
# ---------------------------------------------------------------------------


class TestBareInvocation:
    """Bare ``wet`` prints help and returns 0 (the server is `wet server start`)."""

    def test_bare_invocation_prints_help(self, capsys):
        rc = cli.main([])

        assert rc == 0
        out = capsys.readouterr().out
        assert "server" in out
        assert "config" in out

    def test_bare_invocation_does_not_start_server(self, capsys):
        with patch("wet.server.run_server_blocking") as mock_serve:
            rc = cli.main([])

        mock_serve.assert_not_called()
        assert rc == 0


class TestUnknownSubcommand:
    """argparse rejects unknown subcommands with exit 2."""

    def test_unknown_subcommand_exits_2(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(["bogus"])

        assert excinfo.value.code == 2
        assert "invalid choice" in capsys.readouterr().err

    def test_server_requires_action(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(["server"])

        assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# wet server start / stop / status
# ---------------------------------------------------------------------------


class TestServerStart:
    def test_foreground_calls_run_server_blocking(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_find_locks", lambda port: [])
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9101)),
            patch("wet.server.run_server_blocking") as mock_serve,
        ):
            rc = cli.main(["server", "start", "--foreground", "--port", "9101"])

        mock_serve.assert_called_once_with(host=None, port=9101)
        assert rc == 0

    def test_foreground_without_flags_defers_bind_to_server(self, monkeypatch):
        """No --host/--port: the config file decides the bind inside run_server_blocking."""
        monkeypatch.setattr(cli, "_find_locks", lambda port: [])
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9101)),
            patch("wet.server.run_server_blocking") as mock_serve,
        ):
            rc = cli.main(["server", "start", "--foreground"])

        mock_serve.assert_called_once_with(host=None, port=None)
        assert rc == 0

    def test_foreground_startup_refusal_reports_error(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_find_locks", lambda port: [])
        with (
            patch("wet.runtime.hull_settings", return_value=_hs()),
            patch(
                "wet.server.run_server_blocking",
                side_effect=ValueError("no-auth loopback"),
            ),
        ):
            rc = cli.main(["server", "start", "--foreground"])

        assert rc == 1
        assert "wet server failed to start" in capsys.readouterr().err

    def test_detached_spawn_reports_pid_and_port(self, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_find_locks", lambda port: [])
        proc = MagicMock()
        proc.pid = 5555
        proc.wait.side_effect = __import__("subprocess").TimeoutExpired(
            cmd="wet", timeout=2.0
        )
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9102)),
            patch("wet.cli._spawn_server", return_value=proc) as mock_spawn,
        ):
            rc = cli.main(["server", "start"])

        mock_spawn.assert_called_once_with(
            "127.0.0.1", 9102, explicit_host=False, explicit_port=False
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "pid=5555" in out
        assert "port=9102" in out

    def test_already_running_lock_blocks_start(self, monkeypatch, capsys, locks_dir):
        lock = _write_lock(locks_dir)
        with (
            patch("wet.runtime.hull_settings", return_value=_hs()),
            patch("wet.cli._pid_alive", return_value=True),
            patch("wet.cli._spawn_server") as mock_spawn,
        ):
            rc = cli.main(["server", "start"])

        mock_spawn.assert_not_called()
        assert rc == 1
        err = capsys.readouterr().err
        assert "already running" in err
        assert str(lock) in err

    def test_spawned_process_exiting_immediately_fails_loudly(
        self, monkeypatch, capsys, tmp_path
    ):
        """A server-side startup refusal must surface the log tail, not a phantom start."""
        monkeypatch.setattr(cli, "_find_locks", lambda port: [])
        proc = MagicMock()
        proc.pid = 5556
        proc.returncode = 1
        proc.wait.return_value = 1
        log_path = tmp_path / "wet-server.log"
        log_path.write_text("boom: bad config\n", encoding="utf-8")
        with (
            patch("wet.runtime.hull_settings", return_value=_hs()),
            patch("wet.cli._spawn_server", return_value=proc),
            patch("wet.cli._server_log_path", return_value=log_path),
        ):
            rc = cli.main(["server", "start"])

        assert rc == 1
        assert "exited immediately" in capsys.readouterr().err


class TestServerStop:
    def test_stop_without_locks_is_a_noop_success(self, capsys, locks_dir):
        rc = cli.main(["server", "stop"])

        assert rc == 0
        assert "not running" in capsys.readouterr().out

    def test_stop_kills_live_pid_and_removes_lock(self, monkeypatch, capsys, locks_dir):
        lock = _write_lock(locks_dir)
        # Alive until terminated, then gone (the wait loop re-checks).
        state = {"terminated": False}
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: not state["terminated"])
        monkeypatch.setattr(
            cli,
            "_terminate",
            MagicMock(side_effect=lambda pid: state.update(terminated=True)),
        )
        rc = cli.main(["server", "stop", "--port", "8802"])

        assert rc == 0
        assert "stopped wet server" in capsys.readouterr().out
        assert not lock.exists()

    def test_stop_removes_stale_lock(self, monkeypatch, capsys, locks_dir):
        lock = _write_lock(locks_dir)
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: False)
        rc = cli.main(["server", "stop"])

        assert rc == 0
        assert "removed stale lock" in capsys.readouterr().out
        assert not lock.exists()

    def test_stop_removes_malformed_lock(self, monkeypatch, capsys, locks_dir):
        lock = locks_dir / "wet-8803.lock"
        lock.write_text("garbage\n", encoding="utf-8")
        rc = cli.main(["server", "stop"])

        assert rc == 0
        assert "malformed lock" in capsys.readouterr().out
        assert not lock.exists()

    def test_stop_survivor_returns_nonzero(self, monkeypatch, capsys, locks_dir):
        _write_lock(locks_dir)
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(cli, "_terminate", MagicMock())
        monkeypatch.setattr(cli, "_force_kill", MagicMock())
        rc = cli.main(["server", "stop"])

        assert rc == 1
        assert "still alive" in capsys.readouterr().err


class TestServerStatus:
    def test_status_without_lock_probes_wet_port_override(
        self, monkeypatch, capsys, locks_dir
    ):
        """``WET_PORT`` outranks the config file in the server, so the CLI has
        to resolve it the same way or it probes a port nothing listens on."""
        monkeypatch.setenv("WET_PORT", "8011")
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9103)),
            patch("wet.cli._http_probe", return_value=False),
        ):
            rc = cli.main(["server", "status"])

        assert rc == 1
        out = capsys.readouterr().out
        assert "port 8011" in out
        assert "9103" not in out

    def test_status_with_non_numeric_wet_port_warns_and_uses_config_port(
        self, monkeypatch, capsys, locks_dir
    ):
        """A garbage ``WET_PORT`` is named on stderr (the server would refuse
        it) and the CLI falls back to the configured port."""
        monkeypatch.setenv("WET_PORT", "eighty")
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9103)),
            patch("wet.cli._http_probe", return_value=False),
        ):
            rc = cli.main(["server", "status"])

        assert rc == 1
        captured = capsys.readouterr()
        assert "ignoring non-numeric WET_PORT='eighty'" in captured.err
        assert "port 9103" in captured.out

    def test_status_without_lock_probes_config_port(
        self, monkeypatch, capsys, locks_dir
    ):
        monkeypatch.delenv("WET_PORT", raising=False)
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9103)),
            patch("wet.cli._http_probe", return_value=False),
        ):
            rc = cli.main(["server", "status"])

        assert rc == 1
        out = capsys.readouterr().out
        assert "lock: none" in out
        assert "port 9103" in out
        assert "down" in out

    def test_status_reports_dead_lock(self, monkeypatch, capsys, locks_dir):
        _write_lock(locks_dir)
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: False)
        monkeypatch.setattr(cli, "_http_probe", lambda port: False)
        rc = cli.main(["server", "status"])

        assert rc == 1
        out = capsys.readouterr().out
        assert "dead" in out
        assert "down" in out

    def test_status_reports_live_server(self, monkeypatch, capsys, locks_dir):
        _write_lock(locks_dir, port=8802, pid=99)
        monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(cli, "_http_probe", lambda port: True)
        rc = cli.main(["server", "status"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "alive" in out
        assert "up" in out


# ---------------------------------------------------------------------------
# wet config init / get / set / path / show
# ---------------------------------------------------------------------------


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """Point wet's instance-config root at the test tmp tree."""
    d = tmp_path / "wet-home"
    d.mkdir()
    monkeypatch.setattr("wet.runtime.wet_config_dir", lambda: d)
    monkeypatch.setattr("wet.runtime.wet_config_path", lambda: d / "config.toml")
    return d


class TestConfigCommand:
    def test_init_writes_template(self, capsys, config_dir):
        rc = cli.main(["config", "init"])

        assert rc == 0
        assert (config_dir / "config.toml").is_file()
        assert "wrote" in capsys.readouterr().out

    def test_init_refuses_existing_without_force(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "init"])

        assert rc == 1
        assert "already exists" in capsys.readouterr().err

    def test_init_force_overwrites(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "init", "--force"])

        assert rc == 0

    def test_path_prints_config_location(self, capsys, config_dir):
        rc = cli.main(["config", "path"])

        assert rc == 0
        assert str(config_dir / "config.toml") in capsys.readouterr().out

    def test_show_prints_template_when_missing(self, capsys, config_dir):
        rc = cli.main(["config", "show"])

        assert rc == 0
        assert "[server]" in capsys.readouterr().out

    def test_get_returns_value(self, capsys, config_dir):
        cli.main(["config", "init"])
        capsys.readouterr()  # drain the init banner
        rc = cli.main(["config", "get", "server.port"])

        assert rc == 0
        assert capsys.readouterr().out.strip() == "8000"

    def test_get_never_echoes_a_secret_shaped_key(self, capsys, config_dir):
        """``config get`` of a credential key prints a mask, not the value."""
        (config_dir / "config.toml").write_text(
            '[models.chat]\napi_key = "sk-do-not-print"\n', encoding="utf-8"
        )

        rc = cli.main(["config", "get", "models.chat.api_key"])

        out = capsys.readouterr().out
        assert rc == 0
        assert out.strip() == "*** (value not echoed)"
        assert "sk-do-not-print" not in out

    def test_get_missing_file_hints_init(self, capsys, config_dir):
        rc = cli.main(["config", "get", "server.port"])

        assert rc == 2
        assert "config init" in capsys.readouterr().err

    def test_get_unknown_key_errors(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "get", "server.nope"])

        assert rc == 2
        assert "key not found" in capsys.readouterr().err

    def test_set_updates_existing_key(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "set", "server.port", "9001"])

        assert rc == 0
        data = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
        assert data["server"]["port"] == 9001

    def test_set_inserts_key_under_existing_section(self, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "set", "server.rpm", "120"])

        assert rc == 0
        data = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
        assert data["server"]["rpm"] == 120

    def test_set_missing_section_errors(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "set", "models.nonsense.key", "x"])

        assert rc == 2
        assert "edit the file directly" in capsys.readouterr().err

    def test_set_secret_value_is_not_echoed(self, capsys, config_dir):
        cli.main(["config", "init"])
        rc = cli.main(["config", "set", "models.chat.api_key", "sk-super-secret"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "sk-super-secret" not in out
        assert "***" in out
        data = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
        assert data["models"]["chat"]["api_key"] == "sk-super-secret"

    def test_set_scalar_quoting(self, config_dir):
        cli.main(["config", "init"])
        assert cli.main(["config", "set", "server.auth", "token"]) == 0
        data = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
        assert data["server"]["auth"] == "token"


# ---------------------------------------------------------------------------
# token / users helpers
# ---------------------------------------------------------------------------


class _FakeStdin(io.StringIO):
    """A stdin stand-in whose ``isatty`` answer the test picks."""

    def __init__(self, text: str = "", *, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class TestTokenHash:
    def test_argv_token_is_refused_and_nothing_is_hashed(self, monkeypatch, capsys):
        # A token on argv lands in shell history, so it is refused outright.
        monkeypatch.setattr("sys.stdin", _FakeStdin("", tty=False))
        hasher = MagicMock(return_value="scrypt$never")
        with patch("hull_core.auth.tokens.hash_token", hasher):
            rc = cli.main(["token", "hash", "my-secret-token"])

        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "refusing to read a token from the command line" in captured.err
        assert "my-secret-token" not in captured.err
        hasher.assert_not_called()

    def test_piped_stdin_token_is_hashed(self, monkeypatch, capsys):
        from hull_core.auth.tokens import verify_token

        monkeypatch.setattr("sys.stdin", _FakeStdin("my-secret-token\n", tty=False))
        with patch("getpass.getpass") as prompt:
            rc = cli.main(["token", "hash"])

        assert rc == 0
        prompt.assert_not_called()
        out = capsys.readouterr().out.strip()
        assert "my-secret-token" not in out
        assert out.startswith("scrypt$")
        # The trailing newline from the pipe is not part of the token.
        assert verify_token("my-secret-token", out)

    def test_tty_prompts_without_echo(self, monkeypatch, capsys):
        from hull_core.auth.tokens import verify_token

        monkeypatch.setattr("sys.stdin", _FakeStdin("", tty=True))
        with patch("getpass.getpass", return_value="typed-token") as prompt:
            rc = cli.main(["token", "hash"])

        assert rc == 0
        prompt.assert_called_once_with("Token: ")
        out = capsys.readouterr().out.strip()
        assert "typed-token" not in out
        assert verify_token("typed-token", out)

    def test_empty_token_is_rejected(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.stdin", _FakeStdin("  \n", tty=False))
        hasher = MagicMock(return_value="scrypt$never")
        with patch("hull_core.auth.tokens.hash_token", hasher):
            rc = cli.main(["token", "hash"])

        assert rc == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "empty token" in captured.err
        hasher.assert_not_called()

    def test_help_points_at_stdin_not_an_argv_token(self, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.main(["token", "hash", "--help"])
        assert exc.value.code == 0
        hash_help = capsys.readouterr().out
        assert (
            hash_help.splitlines()[0]
            == "usage: wet token hash [-h] [--profile PROFILE]"
        )
        assert "positional arguments" not in hash_help

        with pytest.raises(SystemExit) as exc:
            cli.main(["token", "--help"])
        assert exc.value.code == 0
        assert "stdin" in capsys.readouterr().out


class TestUsersPath:
    def test_default_users_path(self, monkeypatch, capsys, config_dir):
        with patch("wet.runtime.hull_settings", return_value=_hs()):
            rc = cli.main(["users", "path"])

        assert rc == 0
        assert str(config_dir / "users.toml") in capsys.readouterr().out

    def test_configured_users_file_wins(self, monkeypatch, capsys, tmp_path):
        hs = _hs()
        hs.server.users_file = tmp_path / "custom-users.toml"
        with patch("wet.runtime.hull_settings", return_value=hs):
            rc = cli.main(["users", "path"])

        assert rc == 0
        assert str(tmp_path / "custom-users.toml") in capsys.readouterr().out


# ---------------------------------------------------------------------------
# wet docs list / reindex / reembed
# ---------------------------------------------------------------------------


class TestDocsListSubcommand:
    """`wet docs list` prints the names `docs reindex` accepts."""

    def _patch_docs_db(self, monkeypatch, mock_db):
        monkeypatch.setattr("wet.db.DocsDB", lambda *a, **k: mock_db)

    def test_lists_each_library_with_counts(self, monkeypatch, capsys):
        mock_db = MagicMock()
        mock_db.list_libraries.return_value = [
            {"name": "requests", "versions": 1, "chunks": 412},
            {"name": "torch", "versions": 2, "chunks": 900},
        ]
        self._patch_docs_db(monkeypatch, mock_db)

        rc = cli.main(["docs", "list"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "requests  1 version(s)  412 chunks" in out
        assert "torch  2 version(s)  900 chunks" in out
        mock_db.list_libraries.assert_called_once_with()
        mock_db.close.assert_called_once_with()

    def test_empty_store_explains_the_first_index(self, monkeypatch, capsys):
        mock_db = MagicMock()
        mock_db.list_libraries.return_value = []
        self._patch_docs_db(monkeypatch, mock_db)

        rc = cli.main(["docs", "list"])

        assert rc == 0
        assert "no libraries indexed yet" in capsys.readouterr().out

    def test_docs_help_lists_the_list_action(self, capsys):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(["docs", "--help"])

        assert excinfo.value.code == 0
        assert "list" in capsys.readouterr().out

    def test_identity_mismatch_names_the_failure(self, monkeypatch, capsys):
        """A store built under another model must not print a traceback."""
        from wet.db import EmbeddingModelMismatch

        def _mismatched(*args, **kwargs):
            raise EmbeddingModelMismatch("built with dims=768, now configured 1024")

        monkeypatch.setattr("wet.db.DocsDB", _mismatched)

        rc = cli.main(["docs", "list"])

        assert rc == 1
        assert "wet docs list failed: built with dims=768" in capsys.readouterr().err


class TestDocsReindexSubcommand:
    """`wet docs reindex <library>` opens a standalone DocsDB."""

    def _patch_docs_db(self, monkeypatch, mock_db):
        monkeypatch.setattr("wet.db.DocsDB", lambda *a, **k: mock_db)

    def test_reindex_known_library_clears_chunks(self, monkeypatch, capsys, tmp_path):
        mock_db = MagicMock()
        mock_db.get_library.return_value = {"id": "lib-1", "name": "requests"}
        mock_db.get_best_version.return_value = {"id": "ver-1"}
        self._patch_docs_db(monkeypatch, mock_db)

        rc = cli.main(["docs", "reindex", "requests"])

        mock_db.get_library.assert_called_once_with("requests")
        mock_db.get_best_version.assert_called_once_with("lib-1")
        mock_db.clear_version_chunks.assert_called_once_with("ver-1")
        mock_db.reset_version_index.assert_called_once_with("ver-1")
        assert rc == 0
        assert '"status": "cleared"' in capsys.readouterr().out

    def test_reindex_unknown_library_returns_error(self, monkeypatch, capsys):
        mock_db = MagicMock()
        mock_db.get_library.return_value = None
        self._patch_docs_db(monkeypatch, mock_db)

        rc = cli.main(["docs", "reindex", "ghost-lib"])

        mock_db.get_best_version.assert_not_called()
        assert rc == 1
        assert "not found" in capsys.readouterr().out

    def test_reindex_unknown_library_names_the_discovery_command(
        self, monkeypatch, capsys
    ):
        """A dead end must name the command that fixes it (like config get/set)."""
        mock_db = MagicMock()
        mock_db.get_library.return_value = None
        self._patch_docs_db(monkeypatch, mock_db)

        rc = cli.main(["docs", "reindex", "ghost-lib"])

        assert rc == 1
        assert "`wet docs list`" in capsys.readouterr().out


class TestDocsReembedSubcommand:
    def test_reembed_happy_path(self, monkeypatch, capsys):
        result = {
            "status": "complete",
            "missing": 3,
            "embedded": 3,
            "remaining": 0,
            "model": "openai-spec:embed",
            "dims": 768,
            "vectors_present": 10,
            "chunks_total": 10,
            "db_path": "/tmp/docs.db",
        }
        with patch(
            "wet.docs_reembed.reembed", new_callable=AsyncMock, return_value=result
        ):
            rc = cli.main(["docs", "reembed", "--dry-run"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "missing:        3" in out
        assert "dims:           768" in out

    def test_reembed_dry_run_says_nothing_was_written(self, monkeypatch, capsys):
        """A dry-run result is headed as such, so nobody mistakes it for a
        completed backfill."""
        result = {"status": "dry-run", "missing": 5, "embedded": 0, "remaining": 5}
        with patch(
            "wet.docs_reembed.reembed", new_callable=AsyncMock, return_value=result
        ):
            rc = cli.main(["docs", "reembed", "--dry-run"])

        out = capsys.readouterr().out
        assert rc == 0
        assert out.startswith("docs reembed dry-run (no writes):")
        assert "complete" not in out

    def test_reembed_error_returns_nonzero(self, monkeypatch, capsys):
        result = {"status": "error", "reason": "embedding model mismatch"}
        with patch(
            "wet.docs_reembed.reembed", new_callable=AsyncMock, return_value=result
        ):
            rc = cli.main(["docs", "reembed"])

        assert rc == 1
        assert "model mismatch" in capsys.readouterr().err

    def test_reembed_unconfigured_cell_returns_3(self, monkeypatch, capsys):
        result = {"status": "pending", "reason": "no embed cell configured"}
        with patch(
            "wet.docs_reembed.reembed", new_callable=AsyncMock, return_value=result
        ):
            rc = cli.main(["docs", "reembed"])

        assert rc == 3
        assert "no embed cell configured" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# wet search (consumer over streamable HTTP) + warmup
# ---------------------------------------------------------------------------


class TestSearchSubcommand:
    def test_connection_failure_hints_server_start(self, monkeypatch, capsys):
        with (
            patch("wet.runtime.hull_settings", return_value=_hs(port=9104)),
            patch(
                "wet.cli._post_rpc",
                return_value=(None, None, None, OSError("refused")),
            ),
        ):
            rc = cli.main(["search", "python testing"])

        assert rc == 2
        err = capsys.readouterr().err
        assert "not running" in err
        assert "wet server start" in err


@pytest.mark.parametrize(
    "block,is_error",
    [
        ('{"error": "backends down"}', True),
        ('  {"results": []}', False),
        ('{"error": ""}', False),
        ("{truncated by a proxy", False),
        ('["not", "an", "object"]', False),
        ("plain text answer", False),
    ],
)
def test_text_block_error_detection(block, is_error):
    """Only a JSON object with a non-empty ``error`` turns the exit code red;
    a brace-led block that is not JSON is ordinary output."""
    assert cli._text_block_is_error(block) is is_error


class TestWarmupSubcommand:
    def test_happy_path(self, capsys):
        result = {"status": "ok", "mode": "local", "steps": []}
        with patch(
            "wet.setup_tool.run_warmup", new_callable=AsyncMock, return_value=result
        ) as mock_warmup:
            rc = cli.main(["warmup"])

        mock_warmup.assert_awaited_once_with()
        assert rc == 0
        assert '"mode": "local"' in capsys.readouterr().out

    def test_error_status_returns_nonzero(self, capsys):
        result = {"status": "error", "steps": []}
        with patch(
            "wet.setup_tool.run_warmup", new_callable=AsyncMock, return_value=result
        ):
            rc = cli.main(["warmup"])

        assert rc == 1


# ---------------------------------------------------------------------------
# documented commands vs the shipped parser
# ---------------------------------------------------------------------------

_DOC_ROOT = Path(__file__).resolve().parents[1]
_DOC_FILES = (
    _DOC_ROOT / "README.md",
    _DOC_ROOT / "CONTRIBUTING.md",
    _DOC_ROOT / "AGENTS.md",
    _DOC_ROOT / "CLAUDE.md",
    _DOC_ROOT / "skills" / "wet" / "SKILL.md",
    *sorted((_DOC_ROOT / "docs").glob("*.md")),
)

# `uv run wet …` and `uvx [--flags] --from <dist> wet …` are launchers, not
# part of the command surface.
_LAUNCHER_RE = re.compile(r"^(?:uv\s+run\s+|uvx\s+.*?--from\s+\S+\s+)")
_PLACEHOLDERS = {"…", "...", "<command>", "<subcommand>"}


_SHELL_LANGS = {"bash", "sh", "shell", "console", "zsh"}


def _spans(text: str) -> list[str]:
    """Every candidate command a markdown doc teaches.

    Two surfaces carry commands: backticked inline code and fenced shell
    blocks. Prose that merely starts with "wet" ("wet runs zero-config …") and
    non-shell fences (architecture diagrams, ``text`` notes) are not commands,
    so only ``bash``/``sh``/``console`` fences are read.
    """
    spans: list[str] = []
    fence_lang: str | None = None
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence_lang = None if fence_lang is not None else line.strip()[3:].strip()
            continue
        if fence_lang is not None:
            if fence_lang.lower() in _SHELL_LANGS:
                command = line.split(" #", 1)[0].strip()
                if command:
                    spans.append(command)
        else:
            spans.extend(re.findall(r"`([^`\n]+)`", line))
    return spans


def _wet_verb(span: str) -> str | None:
    """Return the first argument after ``wet``, or None when not a wet call."""
    token = span.strip()
    while True:
        match = _LAUNCHER_RE.match(token)
        if not match:
            break
        token = token[match.end() :]
    if not token.startswith("wet"):
        return None
    if len(token) > 3 and token[3] not in " \t":
        return None  # `wet-mcp` / `n24q02m-wet` are script names, not calls
    rest = token[3:].strip()
    if not rest:
        return None  # a bare `wet` is documented and legal: it prints usage
    return rest.split()[0]


def _parser_vocabulary() -> tuple[set[str], set[str]]:
    parser = cli.build_parser()
    subcommands: set[str] = set()
    flags: set[str] = set()
    for action in parser._actions:
        flags.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            subcommands.update(action.choices)
    return subcommands, flags


class TestDocumentedCommands:
    """Every command the docs teach must exist in the parser.

    Palette F-1/F-3 (2026-11-11): the skill and README taught `wet doctor`,
    `wet auth`, `wet logout`, `auth google --client-id/--client-secret` and a
    bare-`wet` stdio passthrough with `--http`. The de-hosted CLI has none of
    them, so a reader's first command died in argparse with `invalid choice`.
    """

    def test_every_documented_subcommand_exists(self):
        subcommands, flags = _parser_vocabulary()
        unknown: dict[str, str] = {}
        seen: set[str] = set()

        for path in _DOC_FILES:
            for span in _spans(path.read_text(encoding="utf-8")):
                verb = _wet_verb(span)
                if verb is None or verb in _PLACEHOLDERS or verb.startswith("<"):
                    continue
                if verb.startswith("-"):
                    if verb not in flags:
                        unknown.setdefault(span, path.name)
                    continue
                seen.add(verb)
                if verb not in subcommands:
                    unknown.setdefault(span, path.name)

        assert not unknown, f"documented but absent from the parser: {unknown}"
        # The scanner must actually be reading the docs, not skipping them.
        assert {"server", "config", "docs", "warmup", "search"} <= seen

    def test_removed_oauth_surface_is_not_documented(self):
        text = "\n".join(p.read_text(encoding="utf-8") for p in _DOC_FILES)
        for retired in ("auth google", "--client-id", "--client-secret"):
            assert retired not in text

    def test_scanner_would_catch_the_retired_commands(self):
        """Prove the guard fails on the strings F-1/F-3 removed."""
        assert _wet_verb("wet doctor") == "doctor"
        assert _wet_verb("wet auth") == "auth"
        assert _wet_verb("wet --http") == "--http"
        assert (
            _wet_verb("uvx --python 3.13 --from n24q02m-wet wet server start")
            == "server"
        )
        assert _wet_verb("uv run wet") is None
        assert _wet_verb("wet-mcp") is None

        subcommands, flags = _parser_vocabulary()
        assert "doctor" in subcommands
        assert "auth" not in subcommands
        assert "logout" not in subcommands
        assert "--http" not in flags


class TestStatusPrefixAndDoctorQuiet:
    def test_status_does_not_double_wet_prefix(self, capsys, tmp_path):
        fake_report = {"status": "ok", "total_checks": 1}
        with (
            patch("wet.doctor.run_doctor", return_value=fake_report),
            patch("wet.runtime.wet_config_path", return_value=tmp_path / "config.toml"),
            patch.object(cli, "_raw_version", return_value="3.32.1"),
        ):
            rc = cli.main(["status"])

        assert rc == 0
        out = capsys.readouterr().out.strip()
        assert out.startswith("wet 3.32.1: ok")
        assert "wet wet" not in out

    def test_doctor_search_chain_suppresses_skip_warning(self, monkeypatch):
        from wet import doctor
        from wet.sources import search_backends

        calls: list[dict] = []

        def fake_with_skips(searxng_url=None, *, log_skips=True):
            calls.append({"log_skips": log_skips})
            return [], {"tavily": "missing key"}

        monkeypatch.setattr(doctor, "search_backends_with_skips", fake_with_skips)
        monkeypatch.setattr(doctor, "chain_backend_names", lambda: ["tavily"])
        chk = doctor._check_search_chain()
        assert chk.status == "warn"
        assert calls == [{"log_skips": False}]
        assert search_backends.search_backends_with_skips.__kwdefaults__ == {
            "log_skips": True
        }
