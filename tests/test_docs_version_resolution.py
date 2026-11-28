"""Version ranges in the docs store, docs_query and project locks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from structured import payload

from wet import server as srv
from wet.db import DocsDB
from wet.sources.docs import DocsQueryOptions, query_docs
from wet.sources.project_lock import detect_manifests, lock_project


@pytest.fixture
def db(tmp_path: Path, monkeypatch):
    instance = DocsDB(tmp_path / "docs.db", embedding_dims=0)
    monkeypatch.setattr(srv, "_docs_db", instance)
    yield instance
    instance.close()


def _seed(db: DocsDB, name: str, registry: str | None, versions: list[str]) -> str:
    lib_id = db.upsert_library(name=name, registry=registry)
    for version in versions:
        ver_id = db.upsert_version(library_id=lib_id, version=version)
        db.add_chunks(
            version_id=ver_id,
            library_id=lib_id,
            chunks=[
                {
                    "url": f"https://docs.example/{name}/{version}/state",
                    "title": f"state {version}",
                    "content": f"useState reference for {name} {version}.",
                    "topic": "useState",
                    "token_count": 20,
                }
            ],
        )
        db.mark_version_indexed(ver_id, 1, 1)
    return lib_id


def test_list_indexed_versions_skips_pending(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["18.2.0", "18.3.1"])
    db.upsert_version(library_id=lib_id, version="19.0.0")  # pending
    assert set(db.list_indexed_versions(lib_id)) == {"18.2.0", "18.3.1"}
    assert db.list_indexed_versions("missing") == []


def test_resolve_version_uses_library_registry(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["17.0.2", "18.2.0", "18.3.1", "19.0.0"])
    result = db.resolve_version(lib_id, "^18")
    assert result.version == "18.3.1"
    assert result.ecosystem == "npm"
    assert result.reason == "range"

    py_id = _seed(db, "fastapi", "pypi", ["0.110.0", "0.115.2", "1.0"])
    assert db.resolve_version(py_id, ">=0.110,<1").version == "0.115.2"
    # Poetry caret on a 0.x release stays within the minor.
    assert db.resolve_version(py_id, "^0.110").version == "0.110.0"


def test_resolve_version_explicit_ecosystem_wins(db: DocsDB) -> None:
    lib_id = _seed(db, "tokio", None, ["1.2.3", "1.40.0", "2.0.0"])
    # Cargo: a bare version is a caret requirement.
    assert db.resolve_version(lib_id, "1.30", "cargo").version == "1.40.0"
    # npm: a bare partial version is an x-range.
    assert db.resolve_version(lib_id, "1.2", "npm").version == "1.2.3"
    assert db.resolve_version(lib_id, "1.2", "crates.io").version == "1.40.0"


def test_resolve_version_no_match_and_invalid(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["18.2.0"])
    none = db.resolve_version(lib_id, "^20")
    assert none.version is None
    assert none.reason == "no_match"
    assert "18.2.0" in none.detail
    bad = db.resolve_version(lib_id, ">=")
    assert bad.reason == "invalid_range"
    empty_id = db.upsert_library(name="empty")
    assert db.resolve_version(empty_id, "^1").reason == "no_candidates"


def test_get_best_version_resolves_ranges(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["17.0.2", "18.2.0", "18.3.1", "19.0.0"])
    best = db.get_best_version(lib_id, "^18.0.0")
    assert best is not None
    assert best["version"] == "18.3.1"
    tilde = db.get_best_version(lib_id, "~17.0")
    assert tilde is not None
    assert tilde["version"] == "17.0.2"
    # Exact pins and the latest fallback keep their old behavior.
    exact = db.get_best_version(lib_id, "18.2.0")
    assert exact is not None
    assert exact["version"] == "18.2.0"
    assert db.get_best_version(lib_id, "^25") is not None


def test_query_docs_resolves_range(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["17.0.2", "18.2.0", "18.3.1", "19.0.0"])
    results = query_docs(
        db, lib_id, query="useState", options=DocsQueryOptions(version="^18")
    )
    assert results
    assert all("/18.3.1/" in chunk["url"] for chunk in results)

    tilde = query_docs(
        db, lib_id, query="useState", options=DocsQueryOptions(version="~18.2")
    )
    assert tilde and all("/18.2.0/" in chunk["url"] for chunk in tilde)


def test_query_docs_range_without_match_returns_empty(db: DocsDB) -> None:
    lib_id = _seed(db, "react", "npm", ["18.2.0"])
    assert (
        query_docs(
            db, lib_id, query="useState", options=DocsQueryOptions(version="^20")
        )
        == []
    )


def test_query_docs_honors_ecosystem_option(db: DocsDB) -> None:
    lib_id = _seed(db, "tokio", None, ["1.2.3", "1.40.0"])
    cargo = query_docs(
        db,
        lib_id,
        query="useState",
        options=DocsQueryOptions(version="1.2", ecosystem="cargo"),
    )
    assert cargo and all("/1.40.0/" in chunk["url"] for chunk in cargo)


def test_detect_manifests_tags_ecosystem(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^18"}}), encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text("httpx>=0.27\n", encoding="utf-8")
    (tmp_path / "go.mod").write_text(
        "module x\n\nrequire github.com/gin-gonic/gin v1.10.0\n", encoding="utf-8"
    )
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "x"\n[dependencies]\ntokio = "1.40"\n', encoding="utf-8"
    )
    (tmp_path / "Gemfile.lock").write_text(
        "GEM\n  specs:\n    rails (7.1.0)\n", encoding="utf-8"
    )
    found = {entry["id"]: entry for entry in detect_manifests(tmp_path)}
    assert found["react"]["ecosystem"] == "npm"
    assert found["httpx"]["ecosystem"] == "pypi"
    assert found["gin-gonic/gin"]["ecosystem"] == "go"
    assert found["tokio"]["ecosystem"] == "cargo"
    assert found["rails"]["ecosystem"] == "rubygems"


def test_lock_project_records_resolved_versions(tmp_path: Path, db: DocsDB) -> None:
    _seed(db, "react", "npm", ["18.2.0", "18.3.1", "19.0.0"])
    project = tmp_path / "app"
    project.mkdir()
    (project / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^18", "left-pad": "^1"}}),
        encoding="utf-8",
    )
    summary = lock_project(db, project)
    by_name = {entry["name"]: entry for entry in summary["locked_libraries"]}
    assert by_name["react"]["version"] == "^18"
    assert by_name["react"]["ecosystem"] == "npm"
    assert by_name["react"]["resolved_version"] == "18.3.1"
    assert by_name["react"]["resolution"] == "range"
    assert by_name["left-pad"]["resolved_version"] is None
    assert by_name["left-pad"]["resolution"] is None


async def test_server_docs_query_reports_resolution(db: DocsDB) -> None:
    _seed(db, "react", "npm", ["17.0.2", "18.2.0", "18.3.1"])
    out = await srv.search(
        action="docs_query", library="react", version="^18", query="useState"
    )
    data = payload(out)
    assert data["version"] == "^18"
    assert data["resolved_version"] == "18.3.1"
    assert data["version_resolution"]["reason"] == "range"
    assert data["results"]
    assert all("/18.3.1/" in chunk["url"] for chunk in data["results"])


async def test_server_docs_query_no_match_is_explicit(db: DocsDB) -> None:
    _seed(db, "react", "npm", ["18.2.0"])
    out = await srv.search(
        action="docs_query", library="react", version="^20", query="useState"
    )
    data = payload(out)
    assert data["results"] == []
    assert data["total"] == 0
    assert data["resolved_version"] is None
    assert data["version_resolution"]["reason"] == "no_match"
    assert "18.2.0" in data["message"]


async def test_server_docs_query_invalid_range_is_explicit(db: DocsDB) -> None:
    _seed(db, "react", "npm", ["18.2.0"])
    out = await srv.search(
        action="docs_query", library="react", version=">=", query="useState"
    )
    data = payload(out)
    assert data["results"] == []
    assert data["resolved_version"] is None
    assert data["version_resolution"]["reason"] == "invalid_range"
    assert data["message"].startswith("Invalid version range '>='")


async def test_server_docs_query_latest_has_no_resolution(db: DocsDB) -> None:
    _seed(db, "react", "npm", ["18.2.0"])
    out = await srv.search(action="docs_query", library="react", query="useState")
    data = payload(out)
    assert data["version"] == "latest"
    assert data["resolved_version"] is None
    assert data["version_resolution"] is None


async def test_server_docs_query_resolves_lock_range(
    tmp_path: Path, db: DocsDB
) -> None:
    _seed(db, "react", "npm", ["18.2.0", "18.3.1", "19.0.0"])
    project = tmp_path / "locked"
    project.mkdir()
    (project / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^18"}}), encoding="utf-8"
    )
    lock_project(db, project)
    out = await srv.search(
        action="docs_query",
        library="react",
        project_path=str(project.resolve()),
        query="useState",
    )
    data = payload(out)
    assert data["lock_pin"] == "^18"
    assert data["resolved_version"] == "18.3.1"
    assert data["results"]
