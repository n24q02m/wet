"""On a real multi-user HTTP server, each user downloads media into their own dir.

The server runs ``python -m wet.server`` with ``auth = "multi"``. The only
change to the process: the download's URL guard admits the loopback host, so
the test can serve the media itself. alice and bob each download a file named
``photo.png`` with different bytes.
"""

import base64
import json
import sys
import threading
import warnings
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from live_http import spawn_supervised, wait_until_up, wet_server_env
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from process_lifeline import stop_supervised

pytestmark = [pytest.mark.timeout(120)]

_ALICE = "per-user-media-alice"  # test fixture value, not a credential
_BOB = "per-user-media-bob"  # test fixture value, not a credential

_SERVER_ADMITTING_LOOPBACK_MEDIA = (
    "import runpy\n"
    "import httpx\n"
    "import wet.sources.crawler as crawler\n"
    "crawler.is_safe_url = lambda url: True\n"
    "crawler._safe_httpx_client = httpx.AsyncClient\n"
    "runpy.run_module('wet.server', run_name='__main__', alter_sys=True)\n"
)

_MEDIA = {"/alice/photo.png": b"alice's photo", "/bob/photo.png": b"bob's photo"}


class _MediaHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server hook name
        body = _MEDIA.get(self.path)
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


@pytest.fixture
def media_host():
    """A loopback HTTP server for ``_MEDIA``; yields its base URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MediaHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
async def two_user_server(tmp_path):
    """A real ``auth = "multi"`` server with alice and bob.

    Yields (url, the host's download dir, the wet data dir).
    """
    from hull_core.auth.tokens import hash_token

    env = wet_server_env(tmp_path)
    home = (tmp_path / "local-state").resolve()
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
    env.pop("DOWNLOAD_DIR", None)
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
        [sys.executable, "-c", _SERVER_ADMITTING_LOOPBACK_MEDIA], env, log_path
    )
    port = int(env["WET_PORT"])
    try:
        wait_until_up(proc, port, log_path)
        # The default download_dir, ~/.wet/downloads, under the server's home.
        yield f"http://127.0.0.1:{port}/mcp", home / ".wet" / "downloads", data_dir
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


async def _download(session: ClientSession, media_url: str, **args):
    return await session.call_tool(
        "media", {"action": "download", "media_urls": [media_url], **args}
    )


async def test_each_user_downloads_into_their_own_dir(two_user_server, media_host):
    url, host_downloads, data_dir = two_user_server
    answers = {}
    for name, token in (("alice", _ALICE), ("bob", _BOB)):
        async with _session(url, token) as session:
            r = await _download(session, f"{media_host}/{name}/photo.png")
        assert not r.is_error, _first_text(r)[:300]
        assert r.structured_content is not None
        answers[name] = r.structured_content

    for name in ("alice", "bob"):
        own = data_dir / "subs" / name / "downloads" / "photo.png"
        (result,) = answers[name]["results"]
        assert result.get("path") == str(own), result
        assert own.read_bytes() == _MEDIA[f"/{name}/photo.png"]
        (attached,) = answers[name]["files"]
        blob = attached["resource"]["blob"]
        assert base64.b64decode(blob) == _MEDIA[f"/{name}/photo.png"]
    assert not host_downloads.exists(), sorted(host_downloads.rglob("*"))


async def test_a_user_cannot_pick_a_dir_outside_their_own(two_user_server, media_host):
    url, host_downloads, data_dir = two_user_server
    outside = {
        "the host's download dir": host_downloads / "shared",
        "another user's dir": data_dir / "subs" / "bob" / "downloads",
    }
    async with _session(url, _ALICE) as alice:
        for where, output_dir in outside.items():
            r = await _download(
                alice, f"{media_host}/alice/photo.png", output_dir=str(output_dir)
            )
            text = _first_text(r)
            assert "Security Alert" in text, (where, text)
            assert not output_dir.exists(), where
