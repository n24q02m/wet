"""Importing docs from a git repo, a local directory or an OpenAPI spec."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from structured import payload

import wet.docs_import as di
from wet import server as srv
from wet.db import DocsDB
from wet.docs_import import SourceImportError, import_docs_source
from wet.security import UNTRUSTED_SOURCE, UNTRUSTED_WARNING
from wet.sources.docs import DocsQueryOptions, query_docs

FIXTURES = Path(__file__).parent / "fixtures" / "docs_import"
HAS_GIT = shutil.which("git") is not None
needs_git = pytest.mark.skipif(not HAS_GIT, reason="git executable not available")


@pytest.fixture
def db(tmp_path: Path, monkeypatch):
    instance = DocsDB(tmp_path / "docs.db", embedding_dims=0)
    monkeypatch.setattr(srv, "_docs_db", instance)
    yield instance
    instance.close()


@pytest.fixture(autouse=True)
def served_auth_mode(monkeypatch) -> None:
    """Tools run as on a server started with ``auth = "no-auth"``.

    The setattr also undoes, after each test, the mode a started server
    records, so one test's server never decides for the next test.
    """
    monkeypatch.setattr(srv, "_served_auth_mode", "no-auth")


@pytest.fixture
def area(tmp_path: Path, monkeypatch) -> Path:
    """An allowed import area; the settings allowlist points at it."""
    root = tmp_path / "area"
    root.mkdir()
    from wet.config import settings

    monkeypatch.setattr(settings, "docs_import_allowed_dirs", str(root))
    monkeypatch.setattr(settings, "docs_import_allow_private", False)
    return root


def _write(path: Path, text: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _chunks(db: DocsDB) -> list[dict]:
    rows = db._conn.execute(
        "SELECT url, title, content, topic, heading_path FROM doc_chunks"
    ).fetchall()
    return [dict(row) for row in rows]


def _docs_tree(root: Path) -> Path:
    tree = root / "handbook"
    _write(
        tree / "docs" / "guide.md",
        "# Guide\n\n## Install\n\nRun the zephyrine installer to set up the tool.\n",
    )
    _write(
        tree / "docs" / "api.rst",
        "API reference\n=============\n\nCall ``quasar_connect()`` to open a session.\n",
    )
    _write(tree / "notes.txt", "Plain notes about the obsidian cache layer.\n")
    _write(tree / "logo.png", b"\x89PNG\r\n\x1a\n\x00\x00binary")
    _write(tree / "node_modules" / "dep" / "readme.md", "# Dep\n\nvendored text\n")
    _write(tree / ".env", "TOKEN=not-a-real-value\n")
    _write(tree / "config" / ".env.md", "# Secret\n\nshould never be read\n")
    return tree


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Docs Test",
            "-c",
            "user.email=docs-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "init.defaultBranch=main",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo / "README.md", "# Repo\n\nThe tachyon relay overview lives here.\n")
    _write(
        repo / "docs" / "usage.md", "# Usage\n\nStart the tachyon relay with care.\n"
    )
    _write(repo / "src" / "main.py", "print('not documentation')\n")
    _write(repo / "docs" / "big.md", "# Big\n\n" + "x" * 5000 + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "docs")
    head = _git(repo, "rev-parse", "HEAD")
    # A gitlink (submodule entry) must never be read as a file.
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/sub.md")
    _git(repo, "commit", "-q", "-m", "submodule")
    _git(repo, "checkout", "-q", "-b", "v2")
    _write(repo / "docs" / "usage.md", "# Usage v2\n\nThe v2 relay uses gravitons.\n")
    _git(repo, "commit", "-q", "-am", "v2 docs")
    _git(repo, "checkout", "-q", "main")
    # Uncommitted work is not part of the import: it is a clone.
    _write(repo / "docs" / "wip.md", "# WIP\n\nunfinished draft text\n")
    return repo


# ---------------------------------------------------------------------------
# Local directory
# ---------------------------------------------------------------------------


async def test_dir_import_defaults(db: DocsDB, area: Path) -> None:
    tree = _docs_tree(area)
    result = await import_docs_source(db, str(tree), library="handbook")
    assert result["status"] == "imported"
    assert result["source_type"] == "dir"
    assert result["library"] == "handbook"
    assert result["version"] == "latest"
    assert result["documents"] == 3
    assert result["chunks"] >= 3
    assert result["embedded"] is False
    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"config/.env.md": "sensitive"}
    lib = db.get_library("handbook")
    assert lib is not None
    assert db.list_indexed_versions(lib["id"]) == ["latest"]

    hits = query_docs(db, lib["id"], "zephyrine installer", DocsQueryOptions())
    assert hits and "zephyrine" in hits[0]["content"]
    assert hits[0]["url"].endswith("docs/guide.md")
    rst = query_docs(db, lib["id"], "quasar_connect", DocsQueryOptions())
    assert rst and "quasar_connect" in rst[0]["content"]
    txt = query_docs(db, lib["id"], "obsidian cache", DocsQueryOptions())
    assert txt and txt[0]["title"] == "notes.txt"
    assert not query_docs(db, lib["id"], "vendored", DocsQueryOptions())


async def test_dir_import_default_library_name_and_version(
    db: DocsDB, area: Path
) -> None:
    tree = _docs_tree(area)
    result = await import_docs_source(db, str(tree), version="2.1.0")
    assert result["library"] == "handbook"
    assert result["version"] == "2.1.0"
    assert db.get_library("handbook") is not None


async def test_dir_import_globs(db: DocsDB, area: Path) -> None:
    tree = area / "site"
    _write(tree / "docs" / "a.md", "# A\n\nalpha page body text\n")
    _write(tree / "docs" / "nested" / "deep" / "b.md", "# B\n\nbeta page body\n")
    _write(tree / "docs" / "draft-c.md", "# C\n\ndraft page body\n")
    _write(tree / "docs" / "d.rst", "D\n=\n\ndelta page body\n")
    _write(tree / "docs" / "e.txt", "epsilon page body\n")
    _write(tree / "top.md", "# Top\n\ntop page body\n")
    result = await import_docs_source(
        db,
        str(tree),
        include=["docs/**/*.{md,rst}"],
        exclude=["draft-*"],
    )
    assert result["documents"] == 3
    urls = {c["url"].rsplit("/", 1)[-1] for c in _chunks(db)}
    assert urls == {"a.md", "b.md", "d.rst"}


async def test_dir_import_char_class_and_single_char_globs(
    db: DocsDB, area: Path
) -> None:
    tree = area / "notes"
    for name in ("n1.md", "n2.md", "n10.md", "nx.md"):
        _write(tree / name, f"# {name}\n\nbody of {name}\n")
    result = await import_docs_source(db, str(tree), include=["n[0-9].md", "n?0.md"])
    assert result["documents"] == 3
    negated = await import_docs_source(
        db, str(tree), library="neg", include=["n[!0-9].md"]
    )
    assert negated["documents"] == 1


async def test_dir_reimport_replaces_chunks(db: DocsDB, area: Path) -> None:
    tree = area / "re"
    page = _write(tree / "page.md", "# Page\n\nzirconia wording for revision\n")
    await import_docs_source(db, str(tree))
    page.write_text("# Page\n\nbasaltine wording for revision\n", encoding="utf-8")
    result = await import_docs_source(db, str(tree))
    lib_id = result["library_id"]
    assert query_docs(db, lib_id, "basaltine", DocsQueryOptions())
    assert not query_docs(db, lib_id, "zirconia", DocsQueryOptions())


async def test_dir_import_no_match_keeps_existing_chunks(
    db: DocsDB, area: Path
) -> None:
    tree = area / "keep"
    _write(tree / "page.md", "# Page\n\nkept wording stays\n")
    first = await import_docs_source(db, str(tree))
    with pytest.raises(SourceImportError, match="no documents matched"):
        await import_docs_source(db, str(tree), include=["*.adoc"])
    assert query_docs(db, first["library_id"], "kept wording", DocsQueryOptions())


async def test_dir_reimport_failing_midway_keeps_previous_chunks(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    tree = area / "atomic"
    page = _write(tree / "page.md", "# Page\n\nobsidianite wording before\n")
    first = await import_docs_source(db, str(tree))
    page.write_text("# Page\n\nperidotite wording after\n", encoding="utf-8")

    def _boom(self, chunk_ids, embeddings):
        raise RuntimeError("vector store down")

    # The failure lands after the old chunks were deleted and the new rows
    # written; the swap must roll back as one unit.
    monkeypatch.setattr(DocsDB, "_add_chunk_vectors", _boom)
    with pytest.raises(RuntimeError, match="vector store down"):
        await import_docs_source(db, str(tree))
    lib_id = first["library_id"]
    assert query_docs(db, lib_id, "obsidianite", DocsQueryOptions())
    assert not query_docs(db, lib_id, "peridotite", DocsQueryOptions())
    assert len(_chunks(db)) == first["chunks"]


async def test_concurrent_imports_of_one_version_do_not_duplicate_chunks(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    import asyncio
    import threading

    tree = area / "race"
    _write(tree / "page.md", "# Page\n\nconcurrent import wording\n")
    _write(tree / "other.md", "# Other\n\nsecond page wording\n")
    single = await import_docs_source(db, str(tree), library="race")

    # Force the interleaving that duplicated chunks when the clear and the
    # insert were separate commits: both imports finish the clear before
    # either inserts. The atomic path is entered by both imports together.
    cleared = threading.Barrier(2, timeout=5)
    entered = threading.Barrier(2, timeout=5)
    original_clear = DocsDB.clear_version_chunks

    def _clear(self, version_id):
        removed = original_clear(self, version_id)
        cleared.wait()
        return removed

    monkeypatch.setattr(DocsDB, "clear_version_chunks", _clear)
    original_replace = getattr(DocsDB, "replace_version_chunks", None)
    if original_replace is not None:

        def _replace(self, *args, **kwargs):
            entered.wait()
            return original_replace(self, *args, **kwargs)

        monkeypatch.setattr(DocsDB, "replace_version_chunks", _replace)

    results = await asyncio.gather(
        import_docs_source(db, str(tree), library="race"),
        import_docs_source(db, str(tree), library="race"),
    )
    assert {r["version_id"] for r in results} == {single["version_id"]}
    assert len(_chunks(db)) == single["chunks"]


async def test_dir_import_skips_binary_and_large_files(db: DocsDB, area: Path) -> None:
    tree = area / "mixed"
    _write(tree / "ok.md", "# Ok\n\nsmall readable page\n")
    _write(tree / "huge.md", "# Huge\n\n" + "y" * 4000)
    _write(tree / "blob.txt", b"text\x00with a nul byte")
    result = await import_docs_source(db, str(tree), max_file_bytes=1000)
    assert result["documents"] == 1
    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"huge.md": "too_large", "blob.txt": "binary"}
    assert result["skipped_total"] == 2


async def test_dir_import_limits(db: DocsDB, area: Path) -> None:
    tree = area / "many"
    for i in range(3):
        _write(tree / f"p{i}.md", f"# P{i}\n\npage number {i} body\n")
    with pytest.raises(SourceImportError, match="more than 2 files"):
        await import_docs_source(db, str(tree), max_files=2)
    with pytest.raises(SourceImportError, match="total size"):
        await import_docs_source(db, str(tree), max_total_bytes=40)


async def test_dir_import_skips_the_servers_config_by_location(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    """A custom N24Q02M_HOME inside the import area: the server's own config
    is skipped and its dir refused, while a docs tree's config.toml imports."""
    state = area / "state"
    monkeypatch.setenv("N24Q02M_HOME", str(state))
    _write(state / "wet" / "config.toml", "[server]\nauth = 'no-auth'\n")
    _write(area / "site" / "config.toml", 'title = "Handbook site"\n')
    _write(area / "site" / "index.md", "# Home\n\nwelcome page body\n")

    result = await import_docs_source(
        db, str(area), library="site", include=["*.md", "*.toml"]
    )

    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"state/wet/config.toml": "sensitive"}
    assert result["documents"] == 2
    with pytest.raises(SourceImportError, match="sensitive"):
        await import_docs_source(db, str(state / "wet"), source_type="dir")


async def test_dir_import_rejects_traversal_and_outside_paths(
    db: DocsDB, area: Path, tmp_path: Path
) -> None:
    with pytest.raises(SourceImportError, match="'..'"):
        await import_docs_source(db, str(area / ".." / "area"))
    outside = tmp_path / "outside"
    _write(outside / "page.md", "# Out\n\noutside body\n")
    with pytest.raises(SourceImportError, match="outside the allowed"):
        await import_docs_source(db, str(outside))
    with pytest.raises(SourceImportError, match="does not exist"):
        await import_docs_source(db, str(area / "missing"))
    secret = area / ".ssh"
    _write(secret / "notes.md", "# Keys\n\nnope\n")
    with pytest.raises(SourceImportError, match="sensitive"):
        await import_docs_source(db, str(secret), source_type="dir")


async def test_dir_import_rejects_root_allowlist(db: DocsDB, tmp_path: Path) -> None:
    tree = tmp_path / "rooted"
    _write(tree / "page.md", "# Page\n\nroot allowlist body\n")
    with pytest.raises(SourceImportError, match="outside the allowed"):
        await import_docs_source(
            db, str(tree), allowed_dirs=[Path(tmp_path.anchor or "/")]
        )


async def test_dir_import_default_allowlist_is_cwd_and_temp(
    db: DocsDB, tmp_path: Path, monkeypatch
) -> None:
    from wet.config import settings

    monkeypatch.setattr(settings, "docs_import_allowed_dirs", "")
    tree = tmp_path / "default-allow"
    _write(tree / "page.md", "# Page\n\ndefault allowlist body\n")
    monkeypatch.chdir(tree)
    result = await import_docs_source(db, ".")
    assert result["documents"] == 1


async def test_dir_import_does_not_follow_symlinks(
    db: DocsDB, area: Path, tmp_path: Path
) -> None:
    secret_dir = tmp_path / "private-notes"
    _write(secret_dir / "inside.md", "# Hidden\n\nlinked secret body\n")
    secret_file = _write(tmp_path / "secret.md", "# Secret\n\nlinked file body\n")
    tree = area / "linked"
    _write(tree / "real.md", "# Real\n\nreal page body\n")
    try:
        os.symlink(secret_file, tree / "alias.md")
        os.symlink(secret_dir, tree / "alias-dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    result = await import_docs_source(db, str(tree))
    assert result["documents"] == 1
    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped.get("alias.md") == "symlink"
    lib_id = result["library_id"]
    assert not query_docs(db, lib_id, "linked secret", DocsQueryOptions())
    assert not query_docs(db, lib_id, "linked file", DocsQueryOptions())


@pytest.mark.parametrize(
    "pattern",
    ["../*.md", "/etc/*.md", "C:/docs/*.md", "docs/../../x.md", "a\x00b", "x" * 300],
)
async def test_glob_validation(db: DocsDB, area: Path, pattern: str) -> None:
    tree = area / "globs"
    _write(tree / "page.md", "# Page\n\nbody\n")
    with pytest.raises(SourceImportError, match="glob"):
        await import_docs_source(db, str(tree), include=[pattern])


def test_glob_translation_rules() -> None:
    assert di._path_matches("docs/a/b/c.md", ["docs/**/*.md"])
    assert di._path_matches("docs/c.md", ["docs/**/*.md"])
    assert di._path_matches("x/y/README.MD", ["*.md"])
    assert not di._path_matches("docs/c.md", ["docs/*.rst"])
    assert di._path_matches("docs/c.md", ["docs/**"])
    assert di._path_matches("lit+eral.md", ["lit+eral.md"])
    assert di._path_matches("a[b.md", ["a[b.md"])
    assert di._path_matches("a{b.md", ["a{b.md"])
    assert di._excluded("pkg/node_modules/x/readme.md", ["node_modules"])
    assert di._excluded("build/out/page.md", ["build/**"])
    assert not di._excluded("docs/build.md", ["build"])


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------


@needs_git
async def test_git_local_clone_import(db: DocsDB, area: Path, monkeypatch) -> None:
    repo = _git_repo(area)
    created: list[str] = []
    real_mkdtemp = di.tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(di.tempfile, "mkdtemp", _tracking_mkdtemp)
    result = await import_docs_source(db, str(repo), max_file_bytes=2000)
    assert result["source_type"] == "git"
    assert result["library"] == "repo"
    assert result["ref"] is None
    assert result["documents"] == 2
    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"docs/big.md": "too_large", "vendor/sub.md": "submodule"}
    lib_id = result["library_id"]
    assert query_docs(db, lib_id, "tachyon relay", DocsQueryOptions())
    assert not query_docs(db, lib_id, "unfinished draft", DocsQueryOptions())
    assert not query_docs(db, lib_id, "gravitons", DocsQueryOptions())
    assert created and all(not Path(p).exists() for p in created)


@needs_git
async def test_git_ref_selects_branch(db: DocsDB, area: Path) -> None:
    repo = _git_repo(area)
    result = await import_docs_source(
        db, f"{repo}#v2", library="relay", version="2.0.0"
    )
    assert result["ref"] == "v2"
    lib_id = result["library_id"]
    hits = query_docs(db, lib_id, "gravitons", DocsQueryOptions(version="2.0.0"))
    assert hits


@needs_git
async def test_git_https_flow_runs_without_prompts(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    repo = _git_repo(area)
    seen: list[tuple[list[str], dict[str, str]]] = []
    real_run = di._run_git
    url = "https://git.example.invalid/org/handbook.git"

    def _fake_run(args, *, cwd=None, env, timeout, stdin=None, **capped):
        seen.append((list(args), dict(env)))
        if "clone" in args:
            # Stand in for the network: clone the local fixture instead.
            args = [repo.resolve().as_uri() if a == url else a for a in args]
            env = {**env, "GIT_ALLOW_PROTOCOL": "file"}
        return real_run(args, cwd=cwd, env=env, timeout=timeout, stdin=stdin, **capped)

    checked: list[str] = []

    def _public(target: str, allow_private: bool = False) -> bool:
        checked.append(target)
        return True

    resolved: list[str] = []

    def _resolve(host: str) -> list[str]:
        resolved.append(host)
        return [_PUBLIC_V4]

    monkeypatch.setattr(di, "_run_git", _fake_run)
    monkeypatch.setattr(di, "_url_is_public", _public)
    monkeypatch.setattr(di, "_resolve_host", _resolve)
    monkeypatch.setenv("GIT_ASKPASS", "askpass-helper")
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    result = await import_docs_source(db, f"{url}#v2")
    assert result["source"] == url
    assert result["library"] == "handbook"
    assert result["ref"] == "v2"
    assert result["documents"] == 3
    assert checked == [url]
    assert resolved == ["git.example.invalid"]
    clone_args, env = next((a, e) for a, e in seen if "clone" in a)
    # git connects to the address that was checked, not to a fresh lookup.
    pin = f"http.curloptResolve=git.example.invalid:443:{_PUBLIC_V4}"
    assert clone_args[clone_args.index(pin) - 1] == "-c"
    assert clone_args.index(pin) < clone_args.index("clone")
    assert clone_args[clone_args.index("--depth") + 1] == "1"
    assert clone_args[clone_args.index("--branch") + 1] == "v2"
    assert clone_args[clone_args.index("--") + 1] == url
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GCM_INTERACTIVE"] == "never"
    assert "GIT_ASKPASS" not in env
    assert "GIT_DIR" not in env


_PUBLIC_V4 = "93.184.215.14"
_PUBLIC_V6 = "2606:4700::6810:84e5"


def _clone_recorder(seen: list[list[str]], version: bytes = b"git version 2.56.0\n"):
    """A ``_run_git`` stand-in: answers ``--version``, records the clone."""

    def _fake_run(args, *, cwd=None, env, timeout, stdin=None, **capped):
        seen.append(list(args))
        if args == ["--version"]:
            return version
        raise SourceImportError("git clone failed: simulated")

    return _fake_run


async def test_git_https_pins_every_checked_address(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(di, "_run_git", _clone_recorder(seen))
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", lambda host: [_PUBLIC_V4, _PUBLIC_V6])
    with pytest.raises(SourceImportError, match="simulated"):
        await import_docs_source(db, "https://Git.Example.invalid:8443/org/docs.git")
    clone = next(args for args in seen if "clone" in args)
    assert (
        f"http.curloptResolve=git.example.invalid:8443:{_PUBLIC_V4},[{_PUBLIC_V6}]"
        in clone
    )


@pytest.mark.parametrize(
    "addresses",
    [
        [_PUBLIC_V4, "10.0.0.7"],
        ["169.254.169.254"],
        ["::ffff:10.0.0.7"],
        ["fe80::1%eth0"],
        ["224.0.0.1"],
        ["not-an-address"],
        [],
    ],
)
async def test_git_https_host_that_resolves_privately_is_refused(
    db: DocsDB, area: Path, monkeypatch, addresses: list[str]
) -> None:
    """The addresses git will use are checked, not only the first lookup."""

    def _never(*args, **kwargs):
        raise AssertionError("git must not run for a refused host")

    monkeypatch.setattr(di, "_run_git", _never)
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", lambda host: addresses)
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "https://rebind.example.invalid/org/repo.git")


async def test_git_https_unresolvable_or_bad_port_is_refused(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    def _gaierror(host: str) -> list[str]:
        raise OSError("name does not resolve")

    def _never(*args, **kwargs):
        raise AssertionError("git must not run for a refused host")

    monkeypatch.setattr(di, "_run_git", _never)
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", _gaierror)
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "https://gone.example.invalid/org/repo.git")
    with pytest.raises(SourceImportError, match="not a valid URL"):
        await import_docs_source(db, "https://git.example.invalid:99999/org/repo.git")


async def test_git_https_private_addresses_are_pinned_when_allowed(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    from wet.config import settings

    seen: list[list[str]] = []
    monkeypatch.setattr(settings, "docs_import_allow_private", True)
    monkeypatch.setattr(di, "_run_git", _clone_recorder(seen))
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", lambda host: ["10.0.0.7"])
    with pytest.raises(SourceImportError, match="simulated"):
        await import_docs_source(db, "https://git.internal.invalid/org/repo.git")
    clone = next(args for args in seen if "clone" in args)
    assert "http.curloptResolve=git.internal.invalid:443:10.0.0.7" in clone


@pytest.mark.parametrize(
    "url", [f"https://{_PUBLIC_V4}/org/repo.git", f"https://[{_PUBLIC_V6}]/r.git"]
)
async def test_git_https_ip_literal_host_needs_no_pin(
    db: DocsDB, area: Path, monkeypatch, url: str
) -> None:
    def _no_lookup(host: str) -> list[str]:
        raise AssertionError("an IP literal is never resolved")

    seen: list[list[str]] = []
    monkeypatch.setattr(di, "_run_git", _clone_recorder(seen))
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", _no_lookup)
    with pytest.raises(SourceImportError, match="simulated"):
        await import_docs_source(db, url)
    clone = next(args for args in seen if "clone" in args)
    assert not any(arg.startswith("http.curloptResolve") for arg in clone)


@pytest.mark.parametrize(
    "version", [b"git version 2.36.4\n", b"git version 1.9.5\n", b"not git\n"]
)
async def test_git_too_old_to_pin_the_address_is_refused(
    db: DocsDB, area: Path, monkeypatch, version: bytes
) -> None:
    """An older git ignores ``http.curloptResolve``: refuse rather than not pin."""
    seen: list[list[str]] = []
    monkeypatch.setattr(di, "_run_git", _clone_recorder(seen, version))
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", lambda host: [_PUBLIC_V4])
    with pytest.raises(SourceImportError, match="git 2.37 or newer"):
        await import_docs_source(db, "https://git.example.invalid/org/repo.git")
    assert seen == [["--version"]]


def test_resolve_host_lists_each_address_once(monkeypatch) -> None:
    def _getaddrinfo(host, port, *args, **kwargs):
        assert host == "git.example.invalid"
        return [
            (2, 1, 6, "", (_PUBLIC_V4, 0)),
            (2, 1, 6, "", (_PUBLIC_V4, 0)),
            (23, 1, 6, "", (_PUBLIC_V6, 0, 0, 0)),
        ]

    monkeypatch.setattr(di.socket, "getaddrinfo", _getaddrinfo)
    assert di._resolve_host("git.example.invalid") == [_PUBLIC_V4, _PUBLIC_V6]


@needs_git
def test_real_git_connects_to_the_pinned_address(tmp_path: Path) -> None:
    """The git on this machine honors the pin (a name that cannot resolve)."""
    import http.server
    import threading

    hosts: list[str] = []

    class _Recorder(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            hosts.append(self.headers.get("Host", ""))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    empty = tmp_path / "gitconfig"
    empty.write_text("", encoding="utf-8")
    env = {
        **di._git_env("https"),
        "GIT_ALLOW_PROTOCOL": "http",
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_NOSYSTEM": "1",
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy"):
        env.pop(name, None)
    pin = di._pin_entry("docs.example.invalid", port, ["127.0.0.1"])
    try:
        with pytest.raises(SourceImportError, match="git ls-remote failed"):
            di._run_git(
                [
                    "-c",
                    f"http.curloptResolve={pin}",
                    "ls-remote",
                    f"http://docs.example.invalid:{port}/repo.git",
                ],
                cwd=tmp_path,
                env=env,
                timeout=30,
            )
    finally:
        server.shutdown()
        server.server_close()
    assert hosts and all(h == f"docs.example.invalid:{port}" for h in hosts)


async def test_git_ssh_forces_batch_mode(db: DocsDB, area: Path, monkeypatch) -> None:
    seen: list[dict[str, str]] = []

    def _fake_run(args, *, cwd=None, env, timeout, stdin=None, **capped):
        seen.append(dict(env))
        raise SourceImportError("git clone failed: simulated")

    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setattr(di, "_run_git", _fake_run)
    monkeypatch.setattr(di, "_git_config_get", lambda key, env: "")
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    with pytest.raises(SourceImportError, match="simulated"):
        await import_docs_source(db, "git@github.com:org/private-docs.git")
    assert seen[0]["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"
    assert seen[0]["GIT_ALLOW_PROTOCOL"] == "ssh"

    seen.clear()
    monkeypatch.setattr(di, "_git_config_get", lambda key, env: "ssh -i key")
    with pytest.raises(SourceImportError):
        await import_docs_source(db, "ssh://git@github.com/org/private-docs.git")
    assert "GIT_SSH_COMMAND" not in seen[0]


async def test_git_private_host_is_blocked(db: DocsDB, area: Path, monkeypatch) -> None:
    def _never(*args, **kwargs):
        raise AssertionError("git must not run for a blocked host")

    monkeypatch.setattr(di, "_run_git", _never)
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: False)
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "https://intranet.example.invalid/org/repo.git")
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "git@intranet.example.invalid:org/repo.git")


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("http://github.com/org/repo.git", "unsupported"),
        ("git://github.com/org/repo.git", "unsupported"),
        ("ftp://example.invalid/repo.git", "unsupported"),
        ("file:///srv/repo.git", "unsupported"),
        ("ext::sh -c touch% /tmp/pwned", "unsupported"),
        ("-uhttps://github.com/org/repo.git", "unsupported"),
        ("https://user:secret-token@github.com/org/repo.git", "credentials"),
        ("https://secret-token@github.com/org/repo.git", "credentials"),
        ("ssh://git:hunter2@github.com/org/repo.git", "credentials"),
        ("https://github.com/org/repo.git#--upload-pack=evil", "ref"),
        ("https://github.com/org/repo.git#a..b", "ref"),
        ("https://github.com/org/repo.git#bad ref", "ref"),
        ("https:///no-host.git", "host"),
        ("ssh://-oProxyCommand=x@github.com/org/repo.git", "unsupported"),
        ("https://[::1/repo.git", "not a valid URL"),
    ],
)
async def test_git_source_validation(
    db: DocsDB, area: Path, monkeypatch, source: str, message: str
) -> None:
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)

    def _never(*args, **kwargs):
        raise AssertionError("git must not run for a rejected source")

    monkeypatch.setattr(di, "_run_git", _never)
    with pytest.raises(SourceImportError, match=message) as exc:
        await import_docs_source(db, source, source_type="git")
    assert "secret-token" not in str(exc.value)
    assert "hunter2" not in str(exc.value)


@needs_git
async def test_git_failure_is_reported_and_cleaned(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    broken = area / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
    created: list[str] = []
    real_mkdtemp = di.tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(di.tempfile, "mkdtemp", _tracking_mkdtemp)
    with pytest.raises(SourceImportError, match="git clone failed"):
        await import_docs_source(db, str(broken))
    assert created and all(not Path(p).exists() for p in created)


def _sized_repo(root: Path, files: dict[str, str | bytes]) -> Path:
    repo = root / "sized"
    repo.mkdir()
    _git(repo, "init", "-q")
    # A local server only honors a clone filter when it allows filters.
    _git(repo, "config", "uploadpack.allowFilter", "true")
    for rel, text in files.items():
        _write(repo / rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "docs")
    return repo


@needs_git
async def test_git_clone_leaves_oversized_blobs_on_the_server(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    """The file cap is applied by the clone filter, not after the download."""
    repo = _sized_repo(
        area,
        {
            "docs/exact.md": b"# Exact\n\n" + b"e" * 1990 + b"\n",  # 2000 bytes
            "docs/over.md": b"# Over\n\n" + b"o" * 1992 + b"\n",  # 2001 bytes
        },
    )
    over = _git(repo, "rev-parse", "HEAD:docs/over.md").encode()
    exact = _git(repo, "rev-parse", "HEAD:docs/exact.md").encode()
    clone_args: list[list[str]] = []
    held: list[dict[bytes, int]] = []
    real_run, real_sizes = di._run_git, di._object_sizes

    def _run(args, **kwargs):
        if "clone" in args:
            clone_args.append(list(args))
        return real_run(args, **kwargs)

    def _sizes(batch: bytes) -> dict[bytes, int]:
        held.append(real_sizes(batch))
        return held[-1]

    monkeypatch.setattr(di, "_run_git", _run)
    monkeypatch.setattr(di, "_object_sizes", _sizes)
    result = await import_docs_source(db, str(repo), max_file_bytes=2000)
    assert "--filter=blob:limit=2001" in clone_args[0]
    assert held[0].get(exact) == 2000
    assert over not in held[0]  # never downloaded
    assert result["documents"] == 1
    assert {item["path"]: item["reason"] for item in result["skipped"]} == {
        "docs/over.md": "too_large"
    }


@needs_git
async def test_git_clone_stops_at_the_byte_ceiling(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    repo = _sized_repo(area, {"docs/noise.md": os.urandom(40_000).hex()})
    created: list[str] = []
    real_mkdtemp = di.tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(di.tempfile, "mkdtemp", _tracking_mkdtemp)
    with pytest.raises(SourceImportError, match="larger than 20000 bytes"):
        await import_docs_source(db, str(repo), max_clone_bytes=20_000)
    assert created and all(not Path(p).exists() for p in created)
    assert _chunks(db) == []


_HOLD = """
import pathlib, sys, time
with open(pathlib.Path(sys.argv[1], "objects", "tmp_pack"), "wb") as held:
    held.write(b"x")
    held.flush()
    time.sleep(1.5)
"""


async def test_clone_dir_is_removed_once_a_stopped_git_lets_go(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    """A killed process can hold its files for a moment (Windows blocks the delete)."""
    import sys
    import time

    repo = area / "repo"
    (repo / ".git").mkdir(parents=True)
    created: list[str] = []
    holders: list[subprocess.Popen] = []
    real_mkdtemp = di.tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    def _stopped_clone(args, **kwargs):
        watch = Path(kwargs["watch"])
        (watch / "objects").mkdir()
        holders.append(subprocess.Popen([sys.executable, "-c", _HOLD, str(watch)]))
        deadline = time.monotonic() + 20
        while not (watch / "objects" / "tmp_pack").exists():
            assert time.monotonic() < deadline, "the holder never opened its file"
            time.sleep(0.02)
        raise SourceImportError(
            "repository is larger than 1 bytes (the clone was stopped)"
        )

    monkeypatch.setattr(di.tempfile, "mkdtemp", _tracking_mkdtemp)
    monkeypatch.setattr(di, "_run_git", _stopped_clone)
    try:
        with pytest.raises(SourceImportError, match="larger than 1 bytes"):
            await import_docs_source(db, str(repo))
    finally:
        for holder in holders:
            holder.wait(timeout=20)
    assert created and all(not Path(p).exists() for p in created)


def test_clone_dir_removal_gives_up_with_a_warning(tmp_path: Path, monkeypatch) -> None:
    from loguru import logger

    stuck = tmp_path / "wet-docs-import-stuck"
    stuck.mkdir()
    attempts: list[str] = []

    def _locked(path, *args, **kwargs):
        attempts.append(str(path))
        raise PermissionError(13, "in use", str(path))

    monkeypatch.setattr(di, "_CLONE_CLEANUP_WAIT_S", 0.3)
    monkeypatch.setattr(di.shutil, "rmtree", _locked)
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        di._remove_clone_dir(str(stuck))  # never raises: it runs in a finally
    finally:
        logger.remove(sink)
    assert len(attempts) > 1
    assert stuck.exists()
    assert any(str(stuck) in w and "could not be removed" in w for w in warnings)


def test_clone_dir_removal_deletes_read_only_packs(tmp_path: Path) -> None:
    import stat

    clone = tmp_path / "wet-docs-import-ro"
    (clone / "objects" / "pack").mkdir(parents=True)
    pack = clone / "objects" / "pack" / "pack-1.pack"
    pack.write_bytes(b"PACK")
    pack.chmod(stat.S_IREAD)  # git writes its packs read-only
    di._remove_clone_dir(str(clone))
    assert not clone.exists()


def test_clone_dir_removal_does_not_stop_at_a_failed_chmod(
    tmp_path: Path, monkeypatch
) -> None:
    clone = tmp_path / "wet-docs-import-chmod"
    clone.mkdir()
    (clone / "HEAD").write_text("ref: refs/heads/main\n")

    def _denied(*args, **kwargs):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(di.os, "chmod", _denied)
    di._remove_clone_dir(str(clone))
    assert not clone.exists()


def test_clone_dir_removal_leaves_a_link_target_alone(
    tmp_path: Path, monkeypatch
) -> None:
    import stat

    target = tmp_path / "outside.txt"
    target.write_text("keep", encoding="utf-8")
    target.chmod(stat.S_IREAD)
    clone = tmp_path / "wet-docs-import-link"
    clone.mkdir()
    try:
        os.symlink(target, clone / "link")
    except OSError:
        pytest.skip("this account cannot create symlinks")
    real_chmod = os.chmod
    chmodded: list[str] = []

    def _chmod(path, mode, **kwargs):
        chmodded.append(os.fspath(path))
        return real_chmod(path, mode, **kwargs)

    # POSIX chmod follows a link to its target; Windows changes the link.
    monkeypatch.setattr(di.os, "chmod", _chmod)
    try:
        di._remove_clone_dir(str(clone))
        assert str(clone / "link") not in chmodded
        assert not clone.exists()
        assert target.read_text(encoding="utf-8") == "keep"
        assert not target.stat().st_mode & stat.S_IWRITE
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.skipif(os.name != "nt", reason="taskkill stops the tree on Windows")
def test_tree_kill_without_taskkill_still_kills_git(monkeypatch) -> None:
    import sys

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    def _missing(*args, **kwargs):
        raise FileNotFoundError(2, "no taskkill")

    monkeypatch.setattr(di.subprocess, "run", _missing)
    try:
        di._kill_process_tree(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode is not None


@pytest.mark.skipif(os.name == "nt", reason="process groups are a POSIX feature")
def test_tree_kill_of_a_group_that_has_already_exited() -> None:
    import sys

    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    di._kill_process_tree(proc)  # the group is gone: nothing to signal
    assert proc.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="process groups are a POSIX feature")
def test_tree_kill_when_the_group_refuses_the_signal(monkeypatch) -> None:
    """macOS answers EPERM for a group left with only zombies; git still dies."""
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )

    def _eperm(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(di.os, "killpg", _eperm)
    try:
        di._kill_process_tree(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode is not None


_GROW = """
import pathlib, sys, time
target = pathlib.Path(sys.argv[1]) / "objects.pack"
with target.open("wb") as out:
    for _ in range(600):
        out.write(b"x" * 65536)
        out.flush()
        time.sleep(0.05)
"""


def test_watched_run_kills_a_clone_that_outgrows_the_ceiling(tmp_path: Path) -> None:
    import sys
    import time

    started = time.monotonic()
    with pytest.raises(SourceImportError, match="larger than 200000 bytes"):
        di._run_watched(
            [sys.executable, "-c", _GROW, str(tmp_path)],
            sub="clone",
            env=dict(os.environ),
            timeout=60,
            watch=tmp_path,
            max_bytes=200_000,
        )
    # Stopped at the ceiling, long before the writer would have finished.
    assert time.monotonic() - started < 20
    size = (tmp_path / "objects.pack").stat().st_size
    time.sleep(0.3)
    assert (tmp_path / "objects.pack").stat().st_size == size


# A parent that leaves the writing to a child, as the git wrapper on Windows
# leaves the clone to the real git and git leaves packs to its helpers.
_SPAWN_GROWER = """
import pathlib, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", sys.argv[3], sys.argv[1]])
pathlib.Path(sys.argv[2]).write_text(str(child.pid))
child.wait()
"""


def test_watched_run_stops_every_process_the_clone_started(tmp_path: Path) -> None:
    import sys
    import time

    import psutil

    watch = tmp_path / "clone"
    watch.mkdir()
    pid_file = tmp_path / "helper.pid"
    with pytest.raises(SourceImportError, match="larger than 200000 bytes"):
        di._run_watched(
            [sys.executable, "-c", _SPAWN_GROWER, str(watch), str(pid_file), _GROW],
            sub="clone",
            env=dict(os.environ),
            timeout=60,
            watch=watch,
            max_bytes=200_000,
        )
    try:
        helper = psutil.Process(int(pid_file.read_text()))
    except psutil.NoSuchProcess:
        helper = None
    try:
        # A stopped helper is gone at once; a surviving one writes for 30 s.
        if helper is not None:
            helper.wait(timeout=5)
    except psutil.TimeoutExpired:
        pytest.fail("a process started by the clone outlived the stop")
    finally:
        if helper is not None and helper.is_running():
            helper.kill()
    size = (watch / "objects.pack").stat().st_size
    time.sleep(0.3)
    assert (watch / "objects.pack").stat().st_size == size


def test_watched_run_stops_git_once_the_import_is_cancelled(tmp_path: Path) -> None:
    import sys
    import threading
    import time

    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(SourceImportError, match="the import was cancelled"):
            di._run_watched(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                sub="clone",
                env=dict(os.environ),
                timeout=60,
                watch=tmp_path,
                max_bytes=1_000_000,
                cancel=cancel,
            )
    finally:
        timer.cancel()
    assert time.monotonic() - started < 20


async def test_a_cancelled_import_stops_the_clone(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    """Cancelling the import (Ctrl-C, a cancelled task) reaches the worker thread."""
    import asyncio
    import threading

    started = threading.Event()
    stopped: list[bool] = []

    def _blocking_clone(args, **kwargs):
        if args == ["--version"]:
            return b"git version 2.56.0\n"
        started.set()
        stopped.append(kwargs["cancel"].wait(10))
        raise SourceImportError("git clone was stopped: the import was cancelled")

    monkeypatch.setattr(di, "_run_git", _blocking_clone)
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(di, "_resolve_host", lambda host: [_PUBLIC_V4])
    task = asyncio.create_task(
        import_docs_source(db, "https://git.example.invalid/org/docs.git")
    )
    assert await asyncio.to_thread(started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(200):
        if stopped:
            break
        await asyncio.sleep(0.05)
    assert stopped == [True]


def test_watched_run_timeout_failure_and_missing_binary(tmp_path: Path) -> None:
    import sys

    env = dict(os.environ)
    with pytest.raises(SourceImportError, match="git clone timed out after 0.5s"):
        di._run_watched(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            sub="clone",
            env=env,
            timeout=0.5,
            watch=tmp_path,
            max_bytes=1_000_000,
        )
    fail = (
        "import sys; sys.stderr.write("
        "\"fatal: unable to access 'https://bob:pw123@host/x.git'\"); sys.exit(128)"
    )
    with pytest.raises(SourceImportError, match="git clone failed") as exc:
        di._run_watched(
            [sys.executable, "-c", fail],
            sub="clone",
            env=env,
            timeout=30,
            watch=tmp_path,
            max_bytes=1_000_000,
        )
    assert "pw123" not in str(exc.value)
    with pytest.raises(SourceImportError, match="exit code 3"):
        di._run_watched(
            [sys.executable, "-c", "raise SystemExit(3)"],
            sub="clone",
            env=env,
            timeout=30,
            watch=tmp_path,
            max_bytes=1_000_000,
        )
    with pytest.raises(SourceImportError, match="git is not installed"):
        di._run_watched(
            [str(tmp_path / "no-such-git")],
            sub="clone",
            env=env,
            timeout=30,
            watch=tmp_path,
            max_bytes=1_000_000,
        )
    di._run_watched(
        [sys.executable, "-c", "pass"],
        sub="clone",
        env=env,
        timeout=30,
        watch=tmp_path,
        max_bytes=1_000_000,
    )


def test_watched_run_checks_the_ceiling_after_git_exits(
    tmp_path: Path, monkeypatch
) -> None:
    """A clone that finishes between two polls is still held to the ceiling."""
    import sys

    # One long poll: the writer exits before the first size check.
    monkeypatch.setattr(di, "_CLONE_POLL_S", 30)
    write = "import pathlib, sys; pathlib.Path(sys.argv[1], 'pack').write_bytes(b'x' * 4096)"
    with pytest.raises(SourceImportError, match="larger than 1000 bytes"):
        di._run_watched(
            [sys.executable, "-c", write, str(tmp_path)],
            sub="clone",
            env=dict(os.environ),
            timeout=60,
            watch=tmp_path,
            max_bytes=1000,
        )


def test_dir_bytes_ignores_files_that_vanish(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "a" / "pack", b"x" * 100)
    _write(tmp_path / "b", b"y" * 10)
    real_lstat = di.os.lstat

    def _lstat(path, *args, **kwargs):
        if str(path).endswith("b"):
            raise FileNotFoundError(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(di.os, "lstat", _lstat)
    assert di._dir_bytes(tmp_path) == 100


def test_git_error_output_is_redacted() -> None:
    text = di._redact("fatal: unable to access 'https://bob:pw123@host/x.git': 403")
    assert "pw123" not in text
    assert "bob" not in text
    assert "https://***@host/x.git" in text
    assert len(di._redact("e" * 5000)) <= 600


@needs_git
def test_run_git_timeout_and_missing_binary(monkeypatch, tmp_path: Path) -> None:
    class _Hung:
        """A git that never answers."""

        def __init__(self, *args, **kwargs) -> None:
            self.returncode = None

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

        def communicate(self, *args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    killed: list[object] = []
    monkeypatch.setattr(di.subprocess, "Popen", _Hung)
    monkeypatch.setattr(di, "_kill_process_tree", killed.append)
    with pytest.raises(SourceImportError, match="timed out"):
        di._run_git(["status"], cwd=tmp_path, env={}, timeout=1)
    # The whole tree is stopped: on Windows git.exe can be a wrapper.
    assert len(killed) == 1 and isinstance(killed[0], _Hung)

    def _missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(di.subprocess, "Popen", _missing)
    with pytest.raises(SourceImportError, match="git is not installed"):
        di._run_git(["status"], cwd=tmp_path, env={}, timeout=1)
    assert di._git_config_get("core.sshCommand", {}) == ""


@needs_git
def test_git_config_get_reads_value(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[core]\n\tsshCommand = ssh -i custom\n", encoding="utf-8")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"}
    assert di._git_config_get("core.sshCommand", env) == "ssh -i custom"


# ---------------------------------------------------------------------------
# OpenAPI / Swagger
# ---------------------------------------------------------------------------


def _copy_fixture(area: Path, name: str) -> Path:
    target = area / name
    shutil.copyfile(FIXTURES / name, target)
    return target


async def test_openapi_yaml_per_operation(db: DocsDB, area: Path) -> None:
    spec = _copy_fixture(area, "petstore.yaml")
    result = await import_docs_source(db, str(spec))
    assert result["source_type"] == "openapi"
    assert result["library"] == "petstore-api"
    assert result["documents"] == 5
    chunks = _chunks(db)
    titles = {c["title"] for c in chunks}
    assert {"GET /pets", "POST /pets", "GET /pets/{petId}", "POST /orders"} <= titles
    assert "GET /health" in titles
    by_title = {}
    for chunk in chunks:
        by_title.setdefault(chunk["title"], []).append(chunk)
    listing = "\n".join(c["content"] for c in by_title["GET /pets"])
    assert "listPets" in listing
    assert "limit" in listing and "query" in listing
    assert "X-Trace-Id" in listing
    assert "name" in listing and "owner" in listing
    assert "circular" in listing
    assert by_title["GET /pets"][0]["topic"] == "pets"
    assert by_title["GET /pets"][0]["url"].endswith("#operation/listPets")
    assert by_title["GET /health"][0]["url"].endswith("#operation/get-health")
    create = "\n".join(c["content"] for c in by_title["POST /pets"])
    assert "nickname" in create and "required" in create
    order = "\n".join(c["content"] for c in by_title["POST /orders"])
    assert "Deprecated" in order and "approved" in order
    lib_id = result["library_id"]
    assert query_docs(db, lib_id, "paged array of pets", DocsQueryOptions())


async def test_openapi_per_tag(db: DocsDB, area: Path) -> None:
    spec = _copy_fixture(area, "petstore.yaml")
    result = await import_docs_source(db, str(spec), split="tag", library="pets")
    assert result["documents"] == 3
    topics = {c["topic"] for c in _chunks(db)}
    assert topics == {"pets", "store", "default"}
    urls = {c["url"].rsplit("#", 1)[-1] for c in _chunks(db)}
    assert urls == {"tag/pets", "tag/store", "tag/default"}


async def test_swagger_json(db: DocsDB, area: Path) -> None:
    spec = _copy_fixture(area, "swagger.json")
    result = await import_docs_source(db, str(spec))
    assert result["library"] == "legacy-users"
    assert result["documents"] == 2
    content = "\n".join(c["content"] for c in _chunks(db))
    assert "page" in content
    assert "email" in content and "displayName" in content
    assert "Request body" in content


async def test_openapi_from_url(db: DocsDB, area: Path, monkeypatch) -> None:
    body = (FIXTURES / "petstore.yaml").read_bytes()
    requested: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=body)

    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(
        di,
        "_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(_handler), **kw),
    )
    url = "https://api.example.invalid/specs/petstore.yaml"
    result = await import_docs_source(db, url)
    assert requested == [url]
    assert result["source_type"] == "openapi"
    assert result["source"] == url
    assert result["documents"] == 5


async def test_openapi_url_errors(db: DocsDB, area: Path, monkeypatch) -> None:
    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)

    def _client_for(response: httpx.Response):
        return lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: response), **kw
        )

    monkeypatch.setattr(di, "_http_client", _client_for(httpx.Response(404)))
    with pytest.raises(SourceImportError, match="HTTP 404"):
        await import_docs_source(db, "https://api.example.invalid/openapi.json")

    monkeypatch.setattr(
        di, "_http_client", _client_for(httpx.Response(200, content=b"{" * 2048))
    )
    with pytest.raises(SourceImportError, match="larger than"):
        await import_docs_source(
            db, "https://api.example.invalid/openapi.json", max_spec_bytes=1024
        )

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(
        di,
        "_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(_boom), **kw),
    )
    with pytest.raises(SourceImportError, match="could not fetch"):
        await import_docs_source(db, "https://api.example.invalid/openapi.json")

    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: False)
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "https://10.0.0.8/openapi.json")
    with pytest.raises(SourceImportError, match="unsupported"):
        await import_docs_source(
            db, "http://api.example.invalid/openapi.json", source_type="openapi"
        )


_SPEC_HOP = f"https://{_PUBLIC_V4}/specs/openapi.yaml"
# The module function, captured before any test replaces it.
_REAL_HTTP_CLIENT = di._http_client


def _real_client_redirecting_to(location: str, seen: list[str]):
    """The real SSRF-guarded client over a mock network: hop 1 redirects."""
    body = (FIXTURES / "petstore.yaml").read_bytes()

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == _SPEC_HOP:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, content=body)

    return lambda **kw: _REAL_HTTP_CLIENT(transport=httpx.MockTransport(_handler), **kw)


@pytest.mark.parametrize(
    "location",
    [
        "http://10.0.0.7/openapi.yaml",
        "http://169.254.169.254/latest/meta-data/openapi.json",
        "http://localhost:8080/openapi.yaml",
        "https://[::1]/openapi.yaml",
    ],
)
async def test_spec_redirect_to_a_private_host_is_blocked_at_that_hop(
    db: DocsDB, area: Path, monkeypatch, location: str
) -> None:
    """No stub for the host check: the real client re-checks every hop."""
    seen: list[str] = []
    monkeypatch.setattr(di, "_http_client", _real_client_redirecting_to(location, seen))
    with pytest.raises(SourceImportError, match="could not fetch the spec"):
        await import_docs_source(db, _SPEC_HOP)
    assert seen == [_SPEC_HOP]
    assert _chunks(db) == []


async def test_spec_redirect_checks_follow_the_allow_private_setting(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    """The same client follows a public hop, and a private one once allowed."""
    from wet.config import settings

    public = "https://93.184.216.34/openapi.yaml"
    seen: list[str] = []
    monkeypatch.setattr(di, "_http_client", _real_client_redirecting_to(public, seen))
    result = await import_docs_source(db, _SPEC_HOP, library="hop-public")
    assert seen == [_SPEC_HOP, public]
    assert result["documents"] == 5

    private = "http://10.0.0.7/openapi.yaml"
    seen.clear()
    monkeypatch.setattr(settings, "docs_import_allow_private", True)
    monkeypatch.setattr(di, "_http_client", _real_client_redirecting_to(private, seen))
    result = await import_docs_source(db, _SPEC_HOP, library="hop-private")
    assert seen == [_SPEC_HOP, private]
    assert result["documents"] == 5


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("openapi: [unclosed", "not valid JSON or YAML"),
        ("- just\n- a list\n", "must be a mapping"),
        ("info: {title: x}\npaths: {}\n", "not an OpenAPI 3.x or Swagger 2.0"),
        ("openapi: 4.0.0\npaths: {}\n", "not an OpenAPI 3.x or Swagger 2.0"),
        ("openapi: 3.1.0\ninfo: {title: Empty}\npaths: {}\n", "no operations"),
        ('{"openapi": "3.0.0", "paths": []}', "paths"),
    ],
)
async def test_openapi_invalid_specs(
    db: DocsDB, area: Path, text: str, message: str
) -> None:
    spec = _write(area / "spec.yaml", text)
    with pytest.raises(SourceImportError, match=message):
        await import_docs_source(db, str(spec))


async def test_openapi_operation_cap(db: DocsDB, area: Path) -> None:
    spec = _copy_fixture(area, "petstore.yaml")
    with pytest.raises(SourceImportError, match="more than 2 operations"):
        await import_docs_source(db, str(spec), max_files=2)


async def test_openapi_file_size_cap(db: DocsDB, area: Path) -> None:
    spec = _copy_fixture(area, "petstore.yaml")
    with pytest.raises(SourceImportError, match="larger than"):
        await import_docs_source(db, str(spec), max_spec_bytes=100)


# ---------------------------------------------------------------------------
# Options, embedding and the tool/CLI surfaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"source_type": "svn"}, "source_type"),
        ({"split": "path"}, "split"),
        ({"library": "bad name!"}, "library"),
        ({"version": "1.0 beta"}, "version"),
        ({"version": "x" * 80}, "version"),
    ],
)
async def test_option_validation(
    db: DocsDB, area: Path, kwargs: dict, message: str
) -> None:
    tree = area / "opts"
    _write(tree / "page.md", "# Page\n\noption body\n")
    with pytest.raises(SourceImportError, match=message):
        await import_docs_source(db, str(tree), **kwargs)


async def test_source_detection_errors(db: DocsDB, area: Path) -> None:
    with pytest.raises(SourceImportError, match="source is required"):
        await import_docs_source(db, "  ")
    single = _write(area / "single.md", "# One\n\nfile body\n")
    with pytest.raises(SourceImportError, match="not a directory"):
        await import_docs_source(db, str(single))
    with pytest.raises(SourceImportError, match="not a git repository"):
        await import_docs_source(db, str(area), source_type="git")
    with pytest.raises(SourceImportError, match="OpenAPI"):
        await import_docs_source(db, str(area), source_type="openapi")


async def test_embedding_outcomes(db: DocsDB, area: Path) -> None:
    tree = area / "embed"
    _write(tree / "page.md", "# Page\n\n## Part\n\nembedding body text here\n")
    seen: list[list[str]] = []

    async def _ok(texts):
        seen.append(texts)
        return [[0.0, 1.0] for _ in texts]

    result = await import_docs_source(db, str(tree), embed=_ok)
    assert result["embedded"] is True
    assert result["keyword_only_reason"] is None
    assert seen and seen[0][0].startswith("Part | Page > Part | ")

    async def _none(texts):
        return None

    result = await import_docs_source(db, str(tree), embed=_none)
    assert result["embedded"] is False
    assert "embedding unavailable" in result["keyword_only_reason"]

    async def _boom(texts):
        raise RuntimeError("backend down")

    result = await import_docs_source(db, str(tree), embed=_boom)
    assert "RuntimeError" in result["keyword_only_reason"]

    async def _short(texts):
        return [[0.0]]

    many = area / "embed-many"
    _write(many / "a.md", "# A\n\nfirst embedding page\n")
    _write(many / "b.md", "# B\n\nsecond embedding page\n")
    result = await import_docs_source(db, str(many), embed=_short)
    assert "returned 1 vectors for 2 chunks" in result["keyword_only_reason"]
    ver = db.get_best_version(result["library_id"])
    assert ver is not None
    assert ver["index_error"] == result["keyword_only_reason"]


async def test_handler_maps_errors(db: DocsDB, area: Path) -> None:
    from wet.handlers.docs_handlers import handle_docs_import_source

    missing = await handle_docs_import_source(db, None)
    assert missing["error"].startswith("Error: source is required")
    no_db = await handle_docs_import_source(None, "x")
    assert no_db == {"error": "Error: Docs database not initialized"}
    bad = await handle_docs_import_source(db, str(area / "missing"))
    assert bad["error"].startswith("Error: ")
    tree = area / "handled"
    _write(tree / "page.md", "# Page\n\nhandler body\n")
    ok = await handle_docs_import_source(db, str(tree), library="handled")
    assert ok["status"] == "imported"


@pytest.fixture
def no_embed(monkeypatch) -> None:
    """Keep server-level imports keyword-only (no local model download)."""
    monkeypatch.setattr("wet.embedder.resolve_embed_backend_for_request", lambda: None)


async def test_server_action_round_trip(db: DocsDB, area: Path, no_embed) -> None:
    tree = area / "served"
    _write(tree / "docs" / "page.md", "# Page\n\nthe served nebula feature\n")
    _write(tree / "docs" / "skip.txt", "not included\n")
    out = await srv.docs_import_source(
        source=str(tree),
        library="served-docs",
        version="1.0.0",
        include_globs=["**/*.md"],
    )
    data = payload(out)
    assert data["status"] == "imported"
    assert data["documents"] == 1
    query = payload(
        await srv.search(
            action="docs_query",
            library="served-docs",
            version="^1",
            query="nebula feature",
        )
    )
    assert query["resolved_version"] == "1.0.0"
    assert query["results"]


async def test_server_action_errors(db: DocsDB, area: Path) -> None:
    missing = payload(await srv.docs_import_source(source=""))
    assert "source is required" in missing["error"]
    bad = payload(await srv.docs_import_source(source=str(area), split="nonsense"))
    assert "split" in bad["error"]


def _as_user(mode: str):
    from hull_core.auth.context import AuthContext, set_current_user

    return set_current_user(AuthContext(uid="a", namespace="user_a", mode=mode))


async def test_multi_user_server_refuses_every_source(
    db: DocsDB, area: Path, no_embed, monkeypatch
) -> None:
    """docs.db is shared by every user: no user may write it on auth=multi."""
    from hull_core.auth.context import reset_current_user

    tree = area / "tenant"
    _write(tree / "page.md", "# Page\n\nthe host operator wording\n")
    seeded = payload(await srv.docs_import_source(source=str(tree), library="react"))
    assert seeded["status"] == "imported"
    before = (db.list_libraries(), _chunks(db))

    def _no_network(*args, **kwargs):
        raise AssertionError("a refused import must not reach the network")

    for name in ("_url_is_public", "_resolve_host", "_http_client", "_run_git"):
        monkeypatch.setattr(di, name, _no_network)
    sources = [
        {"source": str(tree), "library": "react"},
        {"source": str(area / "nope")},
        {"source": str(tree), "source_type": "dir"},
        {"source": "https://github.com/facebook/react.git", "library": "react"},
        {"source": "git@github.com:facebook/react.git#main"},
        {"source": "https://api.example.com/openapi.yaml", "library": "react"},
        {"source": "https://api.example.com/spec", "source_type": "openapi"},
    ]
    token = _as_user("multi")
    try:
        refused = [payload(await srv.docs_import_source(**kw)) for kw in sources]
    finally:
        reset_current_user(token)
    for out in refused:
        assert "multi-user server (auth=multi)" in out["error"], out
    # One refusal for every source: nothing is parsed, so there is no oracle
    # on the host file system or on the reachability of a URL.
    assert len({out["error"] for out in refused}) == 1
    assert (db.list_libraries(), _chunks(db)) == before


@pytest.mark.parametrize("mode", ["no-auth", "token"])
async def test_single_user_modes_still_import(
    db: DocsDB, area: Path, no_embed, mode: str
) -> None:
    from hull_core.auth.context import reset_current_user

    tree = area / f"single-{mode}"
    _write(tree / "page.md", "# Page\n\nsingle user wording\n")
    token = _as_user(mode)
    try:
        out = payload(await srv.docs_import_source(source=str(tree), library=mode))
    finally:
        reset_current_user(token)
    assert out["status"] == "imported"
    assert out["library"] == mode


def _multi_user_config(tmp_path: Path) -> None:
    """Write an instance config that runs the server with ``auth = "multi"``."""
    from hull_core.auth.tokens import hash_token

    from wet.runtime import wet_config_path

    users = _write(
        tmp_path / "users.toml",
        f'[users.alice]\ntoken_hash = "{hash_token("test-token")}"\n'
        'enabled = true\nnamespace = "alice"\n',
    )
    _write(
        wet_config_path(),
        f'[server]\nauth = "multi"\nusers_file = {json.dumps(users.as_posix())}\n',
    )


def _single_user_config() -> None:
    """Rewrite the instance config to ``auth = "no-auth"``, seen at once."""
    from wet.runtime import hull_settings, wet_config_path

    path = _write(wet_config_path(), '[server]\nauth = "no-auth"\n')
    # The settings cache is keyed by mtime: make sure the edit is seen.
    mtime = path.stat().st_mtime + 5
    os.utime(path, (mtime, mtime))
    assert hull_settings().server.auth == "no-auth"


async def test_multi_user_server_refuses_a_call_without_a_request_identity(
    db: DocsDB, area: Path, no_embed, tmp_path: Path
) -> None:
    """A tool run as a background task may not see the caller's identity.

    The auth mode the server started with refuses the import there all the
    same, also once config.toml no longer says multi: the running server
    still authenticates every request against its users file.
    """
    from hull_core.auth.context import current_user

    from wet.handlers.docs_handlers import MULTI_USER_IMPORT_DISABLED
    from wet.runtime import hull_settings

    tree = area / "unbound"
    _write(tree / "page.md", "# Page\n\nunbound caller wording\n")
    _multi_user_config(tmp_path)
    srv.build_http_app(hull_settings())
    _single_user_config()
    assert current_user().mode == "no-auth"  # no request identity is bound
    out = payload(await srv.docs_import_source(source=str(tree), library="unbound"))
    assert out["error"] == MULTI_USER_IMPORT_DISABLED
    assert _chunks(db) == []


async def test_unknown_served_auth_mode_refuses_the_import(
    db: DocsDB, area: Path, no_embed, monkeypatch
) -> None:
    """A process that has not started serving cannot tell its auth mode."""
    from wet.handlers.docs_handlers import MULTI_USER_IMPORT_DISABLED

    tree = area / "unserved"
    _write(tree / "page.md", "# Page\n\nunserved wording\n")
    monkeypatch.setattr(srv, "_served_auth_mode", None)
    out = payload(await srv.docs_import_source(source=str(tree), library="unserved"))
    assert out["error"] == MULTI_USER_IMPORT_DISABLED
    assert _chunks(db) == []


@pytest.mark.parametrize("auth", ["multi", "no-auth"])
def test_stdio_server_records_the_configured_auth_mode(
    tmp_path: Path, monkeypatch, auth: str
) -> None:
    from unittest.mock import patch

    # Start unset: the assertion below then proves run_stdio wrote the mode,
    # whatever the autouse fixture pre-set.
    monkeypatch.setattr(srv, "_served_auth_mode", None)
    if auth == "multi":
        _multi_user_config(tmp_path)
    else:
        _single_user_config()
    with patch.object(srv.mcp, "run"):
        srv.run_stdio()
    assert srv._served_auth_mode == auth


def test_cli_import_source_on_a_multi_user_host(
    db: DocsDB, area: Path, no_embed, tmp_path: Path, capsys
) -> None:
    """The operator imports on the host while the server runs auth=multi."""
    from wet.cli import main

    _multi_user_config(tmp_path)
    tree = area / "operator"
    _write(tree / "page.md", "# Page\n\noperator imported body\n")
    code = main(["docs", "import-source", str(tree), "--library", "operator-docs"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert (out["status"], out["library"], out["documents"]) == (
        "imported",
        "operator-docs",
        1,
    )


async def test_server_embed_adapter(monkeypatch) -> None:
    import wet.embedder as embedder

    async def _no_wait():
        return None

    monkeypatch.setattr(srv, "_wait_for_backend_init", _no_wait)
    monkeypatch.setattr(embedder, "resolve_embed_backend_for_request", lambda: None)
    assert await srv._import_embed_batch(["a"]) is None

    async def _vectors(texts):
        return [[1.0] for _ in texts]

    monkeypatch.setattr(embedder, "resolve_embed_backend_for_request", lambda: object())
    monkeypatch.setattr(srv, "_embed_batch", _vectors)
    assert await srv._import_embed_batch(["a", "b"]) == [[1.0], [1.0]]


def test_cli_import_source(db: DocsDB, area: Path, no_embed, capsys) -> None:
    from wet.cli import main

    tree = area / "cli"
    _write(tree / "page.md", "# Page\n\ncli imported body\n")
    _write(tree / "skip.md", "# Skip\n\nexcluded body\n")
    code = main(
        [
            "docs",
            "import-source",
            str(tree),
            "--library",
            "cli-docs",
            "--version",
            "0.1.0",
            "--exclude",
            "skip.md",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["documents"] == 1
    assert out["library"] == "cli-docs"
    # Skipped paths and git errors carry external text, so the CLI output
    # keeps the untrusted-content markers the MCP tool adds.
    assert out["_untrusted_source"] == UNTRUSTED_SOURCE
    assert out["_untrusted_warning"] == UNTRUSTED_WARNING

    code = main(["docs", "import-source", str(tree / "missing")])
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert out["error"].startswith("Error: ")
    assert out["_untrusted_source"] == UNTRUSTED_SOURCE


# ---------------------------------------------------------------------------
# Edge cases and guards
# ---------------------------------------------------------------------------


async def test_more_option_and_source_errors(db: DocsDB, area: Path) -> None:
    tree = area / "edge"
    _write(tree / "page.md", "# Page\n\nedge body text\n")
    note = _write(area / "note.md", "# Note\n\nnot a spec\n")
    result = await import_docs_source(db, str(tree), version=None)
    assert result["version"] == "latest"
    with pytest.raises(SourceImportError, match="too many include globs"):
        await import_docs_source(db, str(tree), include=["*.md"] * 51)
    bad_globs: list = ["*.md", 3]
    with pytest.raises(SourceImportError, match="non-empty strings"):
        await import_docs_source(db, str(tree), include=bad_globs)
    with pytest.raises(SourceImportError, match="local path"):
        await import_docs_source(
            db, "https://github.com/org/repo.git", source_type="dir"
        )
    with pytest.raises(SourceImportError, match="OpenAPI spec: use https"):
        await import_docs_source(
            db, "ssh://git@github.com/org/spec.yaml", source_type="openapi"
        )
    with pytest.raises(SourceImportError, match="only supported for git"):
        await import_docs_source(db, f"{tree}#main")
    with pytest.raises(SourceImportError, match=r"\.json, \.yaml or \.yml"):
        await import_docs_source(db, str(note), source_type="openapi")
    with pytest.raises(SourceImportError, match="source does not exist"):
        di._resolve_allowed(area / "absent", [area])


def test_url_public_check_and_http_client() -> None:
    assert di._url_is_public("https://127.0.0.1/repo.git") is False
    client = di._http_client(timeout=1.0)
    assert isinstance(client, httpx.AsyncClient)


async def test_ipv6_host_and_scp_without_user(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    checked: list[str] = []

    def _public(target: str, allow_private: bool = False) -> bool:
        checked.append(target)
        return False

    monkeypatch.setattr(di, "_url_is_public", _public)
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "ssh://git@[2001:db8::1]/org/repo.git")
    with pytest.raises(SourceImportError, match="private or unresolvable"):
        await import_docs_source(db, "git.example.invalid:org/repo.git")
    assert checked == [
        "https://[2001:db8::1]/",
        "https://git.example.invalid/",
    ]


def test_glob_helpers_edge_cases(monkeypatch) -> None:
    assert di._path_matches("docs-v2.md", ["docs**.md"])
    assert not di._path_matches("other.md", ["docs**.md"])
    full = dict.fromkeys((f"p{i}" for i in range(512)), di._glob_regex("x"))
    monkeypatch.setattr(di, "_GLOB_CACHE", full)
    assert di._glob_regex("fresh*.md").match("fresh-page.md")
    assert "fresh*.md" not in di._GLOB_CACHE
    assert di._git_subcommand(["-c", "x=y", "--quiet"]) == "command"
    assert di._embed_text({"content": "body only"}) == "body only"


def test_within_handles_resolve_errors(tmp_path: Path, monkeypatch) -> None:
    def _loop(self, strict=False):
        raise RuntimeError("symlink loop")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "resolve", _loop)
        assert di._within(tmp_path / "x", tmp_path) is False


async def test_dir_import_empty_unreadable_and_scan_cap(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    tree = area / "odd"
    _write(tree / "page.md", "# Page\n\nreadable body text\n")
    _write(tree / "blank.md", "   \n\n  \n")
    _write(tree / "locked.md", "# Locked\n\nunreadable body\n")
    real_read = di._read_capped

    def _read(path: Path, limit: int) -> bytes:
        if path.name == "locked.md":
            raise PermissionError("denied")
        return real_read(path, limit)

    monkeypatch.setattr(di, "_read_capped", _read)
    result = await import_docs_source(db, str(tree))
    reasons = {item["path"]: item["reason"] for item in result["skipped"]}
    assert reasons == {"blank.md": "empty", "locked.md": "unreadable"}
    assert result["documents"] == 1

    monkeypatch.setattr(di, "_MAX_SCAN_ENTRIES", 1)
    with pytest.raises(SourceImportError, match="too large to scan"):
        await import_docs_source(db, str(tree))


@needs_git
async def test_git_no_match_and_file_cap(db: DocsDB, area: Path) -> None:
    repo = _git_repo(area)
    with pytest.raises(SourceImportError, match="no documents matched"):
        await import_docs_source(db, str(repo), include=["*.nothing"])
    with pytest.raises(SourceImportError, match="more than 1 files"):
        await import_docs_source(db, str(repo), max_files=1)


def test_tree_entry_selection_skips_links_and_sensitive_paths() -> None:
    oid = b"0" * 40
    big = b"1" * 40
    absent = b"2" * 40
    listing = b"\0".join(
        [
            b"120000 blob " + oid + b"\tdocs/link.md",
            b"100644 blob " + oid + b"\t.ssh/notes.md",
            b"100644 blob " + oid + b"\tdocs/ok.md",
            b"100644 blob " + big + b"\tdocs/big.md",
            # The clone filter left this blob on the server: it was too large.
            b"100644 blob " + absent + b"\tdocs/filtered.md",
            b"malformed entry",
            b"",
        ]
    )
    sizes = di._object_sizes(
        oid + b" 10\n" + big + b" 4096\n" + b"truncated\n" + b"3" * 40 + b" x\n"
    )
    assert sizes == {oid: 10, big: 4096}
    limits = di._Limits(
        max_files=10,
        max_file_bytes=1024,
        max_total_bytes=4096,
        max_spec_bytes=1024,
        git_timeout=5,
    )
    skipped: list[dict[str, str]] = []
    wanted = di._select_tree_entries(listing, sizes, ["*.md"], [], limits, skipped)
    assert wanted == [("docs/ok.md", oid)]
    assert {item["path"]: item["reason"] for item in skipped} == {
        "docs/link.md": "symlink",
        ".ssh/notes.md": "sensitive",
        "docs/big.md": "too_large",
        "docs/filtered.md": "too_large",
    }
    with pytest.raises(SourceImportError, match="unexpected output"):
        di._parse_cat_file_batch(b"garbage", 1)


async def test_openapi_read_error_and_streamed_size_cap(
    db: DocsDB, area: Path, monkeypatch
) -> None:
    spec = _copy_fixture(area, "petstore.yaml")

    def _denied(path: Path, limit: int) -> bytes:
        raise PermissionError("denied")

    with monkeypatch.context() as patched:
        patched.setattr(di, "_read_capped", _denied)
        with pytest.raises(SourceImportError, match="could not read the spec"):
            await import_docs_source(db, str(spec))

    async def _stream():
        yield b"x" * 600
        yield b"x" * 600

    monkeypatch.setattr(di, "_url_is_public", lambda target, allow_private=False: True)
    monkeypatch.setattr(
        di,
        "_http_client",
        lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=_stream())
            ),
            **kw,
        ),
    )
    with pytest.raises(SourceImportError, match="larger than 1024 bytes"):
        await import_docs_source(
            db, "https://api.example.invalid/openapi.yaml", max_spec_bytes=1024
        )


async def test_import_is_a_separate_destructive_tool() -> None:
    tools = {tool.name: tool for tool in await srv.mcp.list_tools()}
    importer = tools["docs_import_source"]
    assert importer.annotations is not None
    assert importer.annotations.read_only_hint is False
    assert importer.annotations.destructive_hint is True
    assert importer.annotations.idempotent_hint is False
    assert importer.annotations.open_world_hint is True
    assert importer.task_config.mode == "optional"
    assert importer.parameters["required"] == ["source"]

    # search keeps its read-only contract and loses every import parameter.
    search = tools["search"]
    assert search.annotations is not None
    assert search.annotations.read_only_hint is True
    assert search.annotations.idempotent_hint is True
    assert "docs_import_source" not in (search.description or "")
    for name in ("source", "source_type", "include_globs", "exclude_globs", "split"):
        assert name not in search.parameters["properties"]


async def test_search_no_longer_runs_the_import(db: DocsDB) -> None:
    out = payload(await srv.search(action="docs_import_source"))
    assert out["error"].startswith("Error: Unknown action 'docs_import_source'")
    assert "use the `docs_import_source` tool" in out["error"]
    assert db.list_libraries() == []


async def test_help_documents_the_import_tool() -> None:
    text = await srv.help("docs_import_source")
    assert text.startswith("# docs_import_source")
    assert "DOCS_IMPORT_ALLOWED_DIRS" in text
