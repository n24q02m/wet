"""Unit tests for per-user media.download directory isolation in multi mode."""

import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from hull_core.auth.context import AuthContext, reset_current_user, set_current_user
from structured import payload

import wet.server as server


def _multi_user(name: str) -> AuthContext:
    return AuthContext(
        uid=name,
        namespace=name,
        mode="multi",
    )


@contextmanager
def bind_user(ctx: AuthContext):
    token = set_current_user(ctx)
    try:
        yield
    finally:
        reset_current_user(token)


async def test_multi_users_download_into_their_own_sub_root_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("N24Q02M_HOME", str(tmp_path / "state"))
    host_downloads = tmp_path / "host-downloads"
    monkeypatch.setattr(server.settings, "download_dir", str(host_downloads))
    monkeypatch.setattr(server, "_served_auth_mode", "multi")

    captured: list[tuple[str, str]] = []

    async def fake_download(media_urls, output_dir, **_kwargs):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        target = out / "photo.png"
        target.write_bytes(b"img")
        captured.append((media_urls[0], str(out)))
        return json.dumps([{"url": media_urls[0], "path": str(target), "size": 3}])

    with patch("wet.sources.crawler.download_media", side_effect=fake_download):
        for name in ("alice", "bob"):
            with bind_user(_multi_user(name)):
                result = await server.media(
                    action="download",
                    media_urls=[f"https://example.org/{name}/photo.png"],
                )
            data = payload(result)
            assert "error" not in data, data
            expected_dir = (
                tmp_path / "state" / "wet" / "subs" / name / "downloads"
            ).resolve()
            assert Path(data["results"][0]["path"]).parent == expected_dir

    assert not host_downloads.exists()


async def test_multi_user_can_download_into_subdir_of_their_own_downloads(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("N24Q02M_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(server, "_served_auth_mode", "multi")

    own_sub = (
        tmp_path / "state" / "wet" / "subs" / "alice" / "downloads" / "gallery"
    ).resolve()

    mock_dl = AsyncMock(
        return_value=json.dumps([{"url": "https://example.org/a.png", "size": 1}])
    )
    with (
        patch("wet.sources.crawler.download_media", mock_dl),
        bind_user(_multi_user("alice")),
    ):
        result = await server.media(
            action="download",
            media_urls=["https://example.org/a.png"],
            output_dir=str(own_sub),
        )

    data = payload(result)
    assert "error" not in data, data
    mock_dl.assert_awaited_once()
    assert Path(mock_dl.call_args.kwargs["output_dir"]) == own_sub


async def test_multi_user_cannot_download_outside_their_own_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("N24Q02M_HOME", str(tmp_path / "state"))
    host_downloads = (tmp_path / "host-downloads").resolve()
    monkeypatch.setattr(server.settings, "download_dir", str(host_downloads))
    monkeypatch.setattr(server, "_served_auth_mode", "multi")

    bob_downloads = (
        tmp_path / "state" / "wet" / "subs" / "bob" / "downloads"
    ).resolve()
    traversal = (
        tmp_path
        / "state"
        / "wet"
        / "subs"
        / "alice"
        / "downloads"
        / ".."
        / ".."
        / "bob"
        / "downloads"
    )

    mock_dl = AsyncMock(return_value=json.dumps([]))
    with (
        patch("wet.sources.crawler.download_media", mock_dl),
        bind_user(_multi_user("alice")),
    ):
        for bad_dir in (host_downloads, bob_downloads, traversal):
            result = await server.media(
                action="download",
                media_urls=["https://example.org/a.png"],
                output_dir=str(bad_dir),
            )
            data = payload(result)
            assert "Security Alert" in data.get("error", ""), (bad_dir, data)

    mock_dl.assert_not_awaited()


async def test_multi_server_fails_closed_when_caller_unbound(tmp_path, monkeypatch):
    monkeypatch.setenv("N24Q02M_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(server, "_served_auth_mode", "multi")

    mock_dl = AsyncMock(return_value=json.dumps([]))
    with patch("wet.sources.crawler.download_media", mock_dl):
        result = await server.media(
            action="download",
            media_urls=["https://example.org/a.png"],
        )

    data = payload(result)
    assert "Security Alert" in data.get("error", ""), data
    mock_dl.assert_not_awaited()


@pytest.mark.parametrize("served_mode", [None, "no-auth", "token"])
async def test_single_user_modes_keep_configured_download_dir(
    tmp_path, monkeypatch, served_mode
):
    host_downloads = (tmp_path / "host-downloads").resolve()
    monkeypatch.setattr(server.settings, "download_dir", str(host_downloads))
    monkeypatch.setattr(server, "_served_auth_mode", served_mode)

    mock_dl = AsyncMock(
        return_value=json.dumps([{"url": "https://example.org/a.png", "size": 1}])
    )
    with patch("wet.sources.crawler.download_media", mock_dl):
        result = await server.media(
            action="download",
            media_urls=["https://example.org/a.png"],
        )

    data = payload(result)
    assert "error" not in data, data
    mock_dl.assert_awaited_once()
    assert Path(mock_dl.call_args.kwargs["output_dir"]) == host_downloads
