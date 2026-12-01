"""On a real multi-user HTTP server, a project lock belongs to its user.

The server runs ``python -m wet.server`` with ``auth = "multi"`` and a docs
store seeded before startup: one library with two indexed versions, and a
lock for the project that the shared default namespace already holds (as a
no-auth run of the same instance would have written it). docs_query reads a
pin only from the caller's own lock.
"""

import json
import sys
import warnings
from contextlib import asynccontextmanager

import httpx2
import pytest
from live_http import spawn_supervised, wait_until_up, wet_server_env
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from process_lifeline import stop_supervised

pytestmark = [pytest.mark.timeout(120)]

_ALICE = "per-user-lock-alice"  # test fixture value, not a credential
_BOB = "per-user-lock-bob"  # test fixture value, not a credential
_LIBRARY = "acme-widgets"


def _seed_docs(db_path, project) -> None:
    from wet.config import settings
    from wet.db import DocsDB
    from wet.runtime import DEFAULT_EMBEDDING_DIMS

    db = DocsDB(
        db_path,
        embedding_dims=DEFAULT_EMBEDDING_DIMS,
        model_identity=settings.resolve_local_embedding_model(),
    )
    try:
        lib_id = db.upsert_library(name=_LIBRARY, canonical_name=_LIBRARY)
        for version in ("1.0.0", "2.0.0"):
            version_id = db.upsert_version(library_id=lib_id, version=version)
            db.add_chunks(
                version_id=version_id,
                library_id=lib_id,
                chunks=[
                    {
                        "url": f"https://example.org/acme/{version}/setup",
                        "title": f"Setup {version}",
                        "content": f"Acme widgets {version} setup guide.",
                        "heading_path": "Guide > Setup",
                        "topic": "setup",
                        "section": "Guide",
                        "token_count": 20,
                    }
                ],
            )
            db.mark_version_indexed(version_id, page_count=1, chunk_count=1)
        db.upsert_project_context(
            str(project),
            [{"id": lib_id, "name": _LIBRARY, "version": "==2.0.0"}],
            sub="default",
        )
    finally:
        db.close()


@pytest.fixture
async def two_user_server(tmp_path):
    """A real ``auth = "multi"`` server with alice and bob; yields (url, project)."""
    from hull_core.auth.tokens import hash_token

    project = (tmp_path / "app").resolve()
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0.1.0"\n'
        f'dependencies = ["{_LIBRARY}==1.0.0"]\n',
        encoding="utf-8",
    )
    env = wet_server_env(tmp_path)
    _seed_docs(tmp_path / "docs.db", project)
    home = tmp_path / "local-state"
    env.update(
        {
            "N24Q02M_HOME": str(home / ".n24q02m"),
            # Startup stays offline: no local model downloads, no search call.
            "RERANK_ENABLED": "false",
            "DISABLE_LOCAL_EMBED": "true",
            "DISABLE_LOCAL_RERANK": "true",
            "SEARCH_BACKENDS": "duckduckgo",
        }
    )
    users_file = tmp_path / "users.toml"
    users_file.write_text(
        "".join(
            f'[users.{name}]\ntoken_hash = "{hash_token(token)}"\n'
            f'enabled = true\nnamespace = "{name}"\n'
            f"allowed_roots = [{json.dumps(project.as_posix())}]\n"
            for name, token in (("alice", _ALICE), ("bob", _BOB))
        ),
        encoding="utf-8",
    )
    data_dir = home / ".n24q02m" / "wet"
    data_dir.mkdir(parents=True)
    (data_dir / "config.toml").write_text(
        "[server]\n"
        'host = "127.0.0.1"\n'
        f"port = {env['WET_PORT']}\n"
        'auth = "multi"\n'
        f"users_file = {json.dumps(users_file.as_posix())}\n",
        encoding="utf-8",
    )
    log_path = tmp_path / "server.log"
    proc = spawn_supervised([sys.executable, "-m", "wet.server"], env, log_path)
    port = int(env["WET_PORT"])
    try:
        wait_until_up(proc, port, log_path)
        yield f"http://127.0.0.1:{port}/mcp", project
    finally:
        stop_supervised(proc)


@asynccontextmanager
async def _session(url: str, token: str):
    """One MCP session over streamable HTTP as the user holding ``token``."""
    try:
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(120.0),
        ) as client:
            async with streamable_http_client(url, http_client=client) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    yield session
    except (RuntimeError, ExceptionGroup) as exc:
        msg = str(exc).lower()
        if "cancel scope" not in msg and "different task" not in msg:
            raise
        warnings.warn(f"Suppressed teardown error: {exc}", RuntimeWarning, stacklevel=1)


def _first_text(result) -> str:
    first = result.content[0]
    return first.text if isinstance(first, TextContent) else repr(first)


async def _docs_query(session: ClientSession, project) -> dict:
    r = await session.call_tool(
        "search",
        {
            "action": "docs_query",
            "library": _LIBRARY,
            "query": "setup guide",
            "project_path": str(project),
        },
    )
    assert not r.is_error, _first_text(r)[:300]
    assert r.structured_content is not None
    return r.structured_content


async def test_docs_query_reads_only_the_callers_project_lock(two_user_server):
    url, project = two_user_server
    async with _session(url, _ALICE) as alice:
        r = await alice.call_tool(
            "search", {"action": "docs_lock_project", "project_path": str(project)}
        )
        assert not r.is_error, _first_text(r)[:300]
        alice_answer = await _docs_query(alice, project)
    async with _session(url, _BOB) as bob:
        bob_answer = await _docs_query(bob, project)

    # alice's lock pins 1.0.0; the default namespace's 2.0.0 is not hers.
    assert (alice_answer["lock_pin"], alice_answer["resolved_version"]) == (
        "==1.0.0",
        "1.0.0",
    ), alice_answer
    # bob has no lock: neither alice's nor the default namespace's applies.
    assert (bob_answer["lock_pin"], bob_answer["resolved_version"]) == (
        None,
        None,
    ), bob_answer
