"""A multi-user server reads caller paths only under the caller's allowed_roots.

``extract(action="convert")``, ``search(action="docs_lock_project")`` and
``search(action="docs_audit")`` take a filesystem path from the caller. On a
server with ``auth = "multi"`` each user may only reach the roots users.toml
grants them; the cwd + temp-dir default the single-user server allows is the
host's, not theirs. No-auth and token mode keep their current behaviour.

Every test calls the real MCP tool function with the identity the auth
middleware would bind for the request.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from hull_core.auth.context import AuthContext, reset_current_user, set_current_user
from structured import payload

from wet import server as srv
from wet.db import DocsDB

SECRET = "bob-private-notes"


@pytest.fixture
def docs_db(tmp_path: Path, monkeypatch):
    db = DocsDB(tmp_path / "docs.db", embedding_dims=0)
    monkeypatch.setattr(srv, "_docs_db", db)
    yield db
    db.close()


@pytest.fixture
def homes(tmp_path: Path, monkeypatch):
    """Two users' directories. Both sit in the cwd and the temp dir, which
    the single-user default allows, so only allowed_roots can keep them apart."""
    alice = tmp_path / "alice"
    bob = tmp_path / "bob"
    (alice / "app").mkdir(parents=True)
    (bob / "app").mkdir(parents=True)
    (alice / "notes.txt").write_text("alice notes", encoding="utf-8")
    (bob / "secret.txt").write_text(SECRET, encoding="utf-8")
    (alice / "app" / "package.json").write_text(
        '{"name": "a", "dependencies": {"react": "^18"}}', encoding="utf-8"
    )
    (bob / "app" / "package.json").write_text(
        '{"name": "b", "dependencies": {"bob-internal-sdk": "^1"}}', encoding="utf-8"
    )
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("wet.config.settings.convert_allowed_dirs", "")
    return alice, bob


@contextmanager
def _caller(monkeypatch, served: str | None, ctx: AuthContext | None):
    """Serve with ``served`` and bind ``ctx`` as the request identity."""
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    token = set_current_user(ctx) if ctx is not None else None
    try:
        yield
    finally:
        if token is not None:
            reset_current_user(token)


def _alice(*roots: Path) -> AuthContext:
    return AuthContext(
        uid="alice",
        namespace="alice",
        mode="multi",
        allowed_roots=tuple(str(r) for r in roots),
    )


def _symlink(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create symlinks")


async def _convert(*paths: Path) -> list[dict]:
    out = await srv.extract(action="convert", paths=[str(p) for p in paths])
    return payload(out)["results"]


async def _search(action: str, project: Path) -> dict:
    return payload(await srv.search(action=action, project_path=str(project)))


# --- convert ------------------------------------------------------------------


async def test_convert_refuses_a_file_outside_the_callers_roots(
    homes, monkeypatch
) -> None:
    alice, bob = homes
    with _caller(monkeypatch, "multi", _alice(alice)):
        items = await _convert(alice / "notes.txt", bob / "secret.txt")

    assert items[0]["content"].strip() == "alice notes"
    assert items[1]["error"] == f"Path rejected: {bob / 'secret.txt'}"
    assert SECRET not in json.dumps(items)


async def test_convert_reads_under_the_roots_outside_the_cwd_and_temp_dir(
    homes, tmp_path, monkeypatch
) -> None:
    """In multi mode the roots replace the cwd + temp-dir default."""
    alice, _ = homes
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(elsewhere))
    monkeypatch.chdir(elsewhere)

    with _caller(monkeypatch, "multi", _alice(alice)):
        items = await _convert(alice / "notes.txt")

    assert items[0]["content"].strip() == "alice notes"


async def test_convert_keeps_an_explicit_allowlist_as_a_cap_in_multi_mode(
    homes, tmp_path, monkeypatch
) -> None:
    """CONVERT_ALLOWED_DIRS still bounds what any root can reach."""
    alice, _ = homes
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr("wet.config.settings.convert_allowed_dirs", str(shared))

    with _caller(monkeypatch, "multi", _alice(alice)):
        items = await _convert(alice / "notes.txt")

    assert items[0]["error"].startswith("Path rejected")


async def test_convert_with_no_roots_grants_nothing(homes, monkeypatch) -> None:
    alice, _ = homes
    with _caller(monkeypatch, "multi", _alice()):
        items = await _convert(alice / "notes.txt")

    assert items[0]["error"].startswith("Path rejected")


async def test_convert_refuses_a_symlink_that_leads_out_of_the_roots(
    homes, monkeypatch
) -> None:
    alice, bob = homes
    _symlink(bob / "secret.txt", alice / "link.txt")

    with _caller(monkeypatch, "multi", _alice(alice)):
        items = await _convert(alice / "link.txt")

    assert items[0]["error"] == f"Path rejected: {alice / 'link.txt'}"
    assert SECRET not in json.dumps(items)


async def test_convert_refuses_a_call_without_an_identity_on_a_multi_server(
    homes, monkeypatch
) -> None:
    """A tool run as a background task may not see the caller's identity:
    the served mode still decides, so the call gets no roots at all."""
    alice, _ = homes
    with _caller(monkeypatch, "multi", None):
        items = await _convert(alice / "notes.txt")

    assert items[0]["error"].startswith("Path rejected")


# --- docs_lock_project / docs_audit ---------------------------------------------


@pytest.mark.parametrize("action", ["docs_lock_project", "docs_audit"])
async def test_project_actions_refuse_a_project_outside_the_callers_roots(
    homes, docs_db, monkeypatch, action
) -> None:
    alice, bob = homes
    with _caller(monkeypatch, "multi", _alice(alice)):
        existing = await _search(action, bob / "app")
        missing = await _search(action, bob / "no-such-app")

    assert existing == missing, "the reply must not tell whether the path exists"
    assert existing["error"].startswith("Error: project_path is outside")
    assert str(bob) not in existing["error"]
    assert "bob-internal-sdk" not in json.dumps(existing)
    assert (
        docs_db.get_project_context(str((bob / "app").resolve()), sub="alice") is None
    )


@pytest.mark.parametrize("action", ["docs_lock_project", "docs_audit"])
async def test_project_actions_with_no_roots_grant_nothing(
    homes, docs_db, monkeypatch, action
) -> None:
    alice, _ = homes
    with _caller(monkeypatch, "multi", _alice()):
        out = await _search(action, alice / "app")

    assert out["error"].startswith("Error: project_path is outside")
    assert (
        docs_db.get_project_context(str((alice / "app").resolve()), sub="alice") is None
    )


@pytest.mark.parametrize("action", ["docs_lock_project", "docs_audit"])
async def test_project_actions_refuse_a_manifest_symlinked_out_of_the_roots(
    homes, docs_db, monkeypatch, action
) -> None:
    alice, bob = homes
    linked = alice / "linked-app"
    linked.mkdir()
    _symlink(bob / "app" / "package.json", linked / "package.json")

    with _caller(monkeypatch, "multi", _alice(alice)):
        out = await _search(action, linked)

    assert out["error"].startswith("Error: project_path is outside")
    assert "bob-internal-sdk" not in json.dumps(out)
    assert docs_db.get_project_context(str(linked.resolve()), sub="alice") is None


@pytest.mark.parametrize("action", ["docs_lock_project", "docs_audit"])
async def test_project_actions_refuse_a_project_dir_symlinked_out_of_the_roots(
    homes, docs_db, monkeypatch, action
) -> None:
    alice, bob = homes
    _symlink(bob / "app", alice / "bob-app")

    with _caller(monkeypatch, "multi", _alice(alice)):
        out = await _search(action, alice / "bob-app")

    assert out["error"].startswith("Error: project_path is outside")
    assert "bob-internal-sdk" not in json.dumps(out)


async def test_project_actions_read_a_project_under_the_roots(
    homes, docs_db, monkeypatch
) -> None:
    alice, _ = homes
    with _caller(monkeypatch, "multi", _alice(alice)):
        locked = await _search("docs_lock_project", alice / "app")
        audit = await _search("docs_audit", alice / "app")

    assert [e["name"] for e in locked["locked_libraries"]] == ["react"]
    assert audit["total_dependencies"] == 1
    stored = docs_db.get_project_context(str((alice / "app").resolve()), sub="alice")
    assert stored is not None


# --- single-user modes keep their behaviour ------------------------------------------


@pytest.mark.parametrize(
    ("served", "ctx"),
    [
        ("no-auth", None),
        (None, None),
        ("token", AuthContext(uid="shared", namespace="default", mode="token")),
    ],
    ids=["no-auth", "in-process", "token"],
)
async def test_single_user_modes_keep_the_cwd_and_temp_allowance(
    homes, docs_db, monkeypatch, served, ctx
) -> None:
    _, bob = homes
    with _caller(monkeypatch, served, ctx):
        items = await _convert(bob / "secret.txt")
        locked = await _search("docs_lock_project", bob / "app")
        audit = await _search("docs_audit", bob / "app")
        missing = await _search("docs_lock_project", bob / "no-such-app")

    assert items[0]["content"].strip() == SECRET
    assert [e["name"] for e in locked["locked_libraries"]] == ["bob-internal-sdk"]
    assert audit["total_dependencies"] == 1
    assert missing["error"].startswith("Error: project_path does not exist")
