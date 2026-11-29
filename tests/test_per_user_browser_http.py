"""Two users of a real multi-user HTTP server browse as two different people.

The server runs ``python -m wet.server`` with ``auth = "multi"``. The only
change to the process: the identity build gets an explicit timezone and
locale, so it does not look up the egress IP and the test needs no network.
The extract call asks for a loopback URL, which the server blocks before any
fetch; the scraping agent (and with it the caller's identity) is built first.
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
from process_lifeline import stop_supervised

pytestmark = [pytest.mark.timeout(120)]

_ALICE = "per-user-browser-alice"  # test fixture value, not a credential
_BOB = "per-user-browser-bob"  # test fixture value, not a credential

_SERVER_WITH_OFFLINE_IDENTITY = (
    "import runpy\n"
    "import hull_web.fingerprint as fingerprint\n"
    "build = fingerprint.build_identity\n"
    "def offline(*, seed, **_):\n"
    "    return build(seed=seed, timezone='UTC', locale='en-US')\n"
    "fingerprint.build_identity = offline\n"
    "runpy.run_module('wet.server', run_name='__main__', alter_sys=True)\n"
)


@pytest.fixture
async def two_user_server(tmp_path):
    """A real ``auth = "multi"`` server with alice and bob; yields (url, data dir)."""
    from hull_core.auth.tokens import hash_token

    env = wet_server_env(tmp_path)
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
    env.pop("WET_IDENTITY_SEED", None)
    env.pop("IDENTITY_PROFILE_DIR", None)
    users_file = tmp_path / "users.toml"
    users_file.write_text(
        "".join(
            f'[users.{name}]\ntoken_hash = "{hash_token(token)}"\n'
            f'enabled = true\nnamespace = "{name}"\n'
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
    proc = spawn_supervised(
        [sys.executable, "-c", _SERVER_WITH_OFFLINE_IDENTITY], env, log_path
    )
    port = int(env["WET_PORT"])
    try:
        wait_until_up(proc, port, log_path)
        yield f"http://127.0.0.1:{port}/mcp", data_dir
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


async def test_each_user_extracts_as_their_own_person(two_user_server):
    url, data_dir = two_user_server
    for token in (_ALICE, _BOB):
        async with _session(url, token) as session:
            r = await session.call_tool(
                "extract", {"action": "extract", "urls": ["http://127.0.0.1:9/"]}
            )
        text = r.content[0].text
        assert "Unsafe URL blocked" in text, text[:300]

    seed_files = {
        ns: data_dir / "subs" / ns / "identity.json" for ns in ("alice", "bob")
    }
    missing = [ns for ns, path in seed_files.items() if not path.exists()]
    assert not missing, f"no identity built for {missing}"
    seeds = {
        ns: json.loads(path.read_text(encoding="utf-8"))["identity_seed"]
        for ns, path in seed_files.items()
    }
    assert seeds["alice"] != seeds["bob"], seeds
