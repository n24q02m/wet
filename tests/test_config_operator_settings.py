"""``config`` on a multi-user server: runtime settings stay with the operator.

The four ``config set`` keys and the search counts in ``config status``
(``search_metrics`` and each provider's ``query_count``) belong to the whole
process, and ``docs_reindex`` and ``warmup`` act on the whole host (the shared
docs store, browser installs and model downloads). With ``auth = "multi"`` the
tool therefore refuses ``set``, ``docs_reindex`` and ``warmup`` and leaves the
counts out of ``status``; the single-user modes keep all of them, and the
operator keeps the host CLI.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structured import payload

from wet import search_metrics
from wet import server as srv
from wet.config import settings

_RUNTIME_VALUES = {
    "log_level": "DEBUG",
    "tool_timeout": "5",
    "wet_cache": "false",
    "wet_search_budget": "3",
}


@pytest.fixture
def runtime_settings(monkeypatch) -> dict:
    """Known starting values for the runtime keys, restored after the test."""
    start = {
        "log_level": "WARNING",
        "tool_timeout": 120,
        "wet_cache": True,
        "wet_search_budget": 0,
    }
    for key, value in start.items():
        monkeypatch.setattr(settings, key, value)
    return start


@pytest.fixture
def recorded_search(monkeypatch) -> None:
    """One search already counted in the process metrics."""
    monkeypatch.setattr(search_metrics, "_query_counts", {"duckduckgo": 1})
    monkeypatch.setattr(search_metrics, "_latency_ema", {"duckduckgo": 0.5})


@pytest.fixture
def indexed_library(monkeypatch) -> MagicMock:
    """A docs store holding one indexed library, ``fastapi``."""
    db = MagicMock()
    db.get_library.return_value = {"id": 1, "name": "fastapi"}
    db.get_best_version.return_value = {"id": 2}
    monkeypatch.setattr(srv, "_docs_db", db)
    return db


@pytest.fixture
def warmup(monkeypatch) -> AsyncMock:
    """``run_warmup`` stand-in: no browser install and no model download."""
    import wet.setup_tool as setup_tool

    run = AsyncMock(return_value={"status": "ok", "steps": []})
    monkeypatch.setattr(setup_tool, "run_warmup", run)
    return run


def _as_user(mode: str):
    from hull_core.auth.context import AuthContext, set_current_user

    return set_current_user(AuthContext(uid="a", namespace="user_a", mode=mode))


@pytest.mark.parametrize("served", ["multi", None])
@pytest.mark.parametrize("key", sorted(_RUNTIME_VALUES))
async def test_set_is_refused_on_a_multi_user_server(
    runtime_settings: dict, monkeypatch, key: str, served: str | None
) -> None:
    """Every key is refused with one error, and no setting changes.

    ``None`` is a process that has not started serving: like
    ``docs_import_source``, it counts as multi-user.
    """
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    with patch("wet.server.logger") as mock_logger:
        out = payload(await srv.config("set", key=key, value=_RUNTIME_VALUES[key]))
    assert "error" in out, out
    assert {k: getattr(settings, k) for k in runtime_settings} == runtime_settings
    mock_logger.remove.assert_not_called()
    assert out == {"error": srv.MULTI_USER_CONFIG_SET_DISABLED}


async def test_set_is_refused_for_a_multi_user_request(
    runtime_settings: dict, monkeypatch
) -> None:
    from hull_core.auth.context import reset_current_user

    monkeypatch.setattr(srv, "_served_auth_mode", "no-auth")
    token = _as_user("multi")
    try:
        out = payload(await srv.config("set", key="tool_timeout", value="5"))
    finally:
        reset_current_user(token)
    assert "error" in out, out
    assert settings.tool_timeout == 120
    # The error tells the caller where the operator changes the settings.
    assert "auth=multi" in out["error"]
    for env_name in ("LOG_LEVEL", "TOOL_TIMEOUT", "WET_CACHE", "WET_SEARCH_BUDGET"):
        assert env_name in out["error"]


@pytest.mark.parametrize("served", ["no-auth", "token"])
async def test_single_user_modes_still_set(
    runtime_settings: dict, monkeypatch, served: str
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    out = payload(await srv.config("set", key="tool_timeout", value="5"))
    assert out == {"status": "updated", "key": "tool_timeout", "value": 5}
    assert settings.tool_timeout == 5


async def test_status_leaves_out_search_metrics_on_a_multi_user_server(
    recorded_search: None, monkeypatch
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", "multi")
    status = payload(await srv.config("status"))
    assert "search_metrics" not in status
    # The rest of the status is still there for the caller.
    assert {"auth", "database", "embedding", "cache", "settings"} <= status.keys()


async def test_status_leaves_out_provider_query_counts_on_a_multi_user_server(
    recorded_search: None, monkeypatch
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", "multi")
    providers = payload(await srv.config("status"))["search_providers"]["providers"]
    counted = {name for name, card in providers.items() if "query_count" in card}
    assert not counted, providers
    # Whether a provider can be used is still reported.
    assert {"circuit_open", "budget_ok"} <= providers["duckduckgo"].keys()


@pytest.mark.parametrize("served", ["no-auth", "token"])
async def test_single_user_status_keeps_search_metrics(
    recorded_search: None, monkeypatch, served: str
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    status = payload(await srv.config("status"))
    assert status["search_metrics"] == {
        "latency_ema_seconds": {"duckduckgo": 0.5},
        "query_counts": {"duckduckgo": 1},
    }
    assert status["search_providers"]["providers"]["duckduckgo"]["query_count"] == 1


@pytest.mark.parametrize("served", ["multi", None])
async def test_docs_reindex_is_refused_on_a_multi_user_server(
    indexed_library: MagicMock, monkeypatch, served: str | None
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    out = payload(await srv.config("docs_reindex", key="fastapi"))
    assert "error" in out, out
    indexed_library.clear_version_chunks.assert_not_called()
    indexed_library.reset_version_index.assert_not_called()
    assert out == {"error": srv.MULTI_USER_DOCS_REINDEX_DISABLED}


@pytest.mark.parametrize("served", ["multi", None])
async def test_warmup_is_refused_on_a_multi_user_server(
    warmup: AsyncMock, monkeypatch, served: str | None
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    out = payload(await srv.config("warmup"))
    assert "error" in out, out
    warmup.assert_not_awaited()
    assert out == {"error": srv.MULTI_USER_WARMUP_DISABLED}


@pytest.mark.parametrize(
    ("action", "host_command"),
    [("docs_reindex", "wet docs reindex"), ("warmup", "wet warmup")],
)
async def test_host_maintenance_is_refused_for_a_multi_user_request(
    indexed_library: MagicMock,
    warmup: AsyncMock,
    monkeypatch,
    action: str,
    host_command: str,
) -> None:
    from hull_core.auth.context import reset_current_user

    monkeypatch.setattr(srv, "_served_auth_mode", "no-auth")
    token = _as_user("multi")
    try:
        out = payload(await srv.config(action, key="fastapi"))
    finally:
        reset_current_user(token)
    assert "error" in out, out
    indexed_library.clear_version_chunks.assert_not_called()
    warmup.assert_not_awaited()
    assert "auth=multi" in out["error"]
    # The error names the host command the operator runs instead.
    assert host_command in out["error"]


@pytest.mark.parametrize("served", ["no-auth", "token"])
async def test_single_user_modes_still_reindex_and_warm_up(
    indexed_library: MagicMock, warmup: AsyncMock, monkeypatch, served: str
) -> None:
    monkeypatch.setattr(srv, "_served_auth_mode", served)
    out = payload(await srv.config("docs_reindex", key="fastapi"))
    assert out["status"] == "cleared", out
    indexed_library.clear_version_chunks.assert_called_once_with(2)
    indexed_library.reset_version_index.assert_called_once_with(2)
    assert payload(await srv.config("warmup")) == {"status": "ok", "steps": []}
    warmup.assert_awaited_once()


def test_cli_docs_reindex_and_warmup_on_a_multi_user_host(
    warmup: AsyncMock, monkeypatch
) -> None:
    """The operator still re-indexes and warms up the host with the CLI."""
    import wet.db
    from wet import cli

    monkeypatch.setattr(srv, "_served_auth_mode", "multi")
    db = MagicMock()
    db.get_library.return_value = {"id": 1, "name": "fastapi"}
    db.get_best_version.return_value = {"id": 2}
    monkeypatch.setattr(wet.db, "DocsDB", MagicMock(return_value=db))
    assert cli.main(["docs", "reindex", "fastapi"]) == 0
    db.clear_version_chunks.assert_called_once_with(2)
    assert cli.main(["warmup"]) == 0
    warmup.assert_awaited_once()


def test_cli_config_set_on_a_multi_user_host(monkeypatch, capsys) -> None:
    """The operator still edits the instance config with ``wet config set``."""
    import tomllib

    from wet import cli
    from wet.runtime import wet_config_path

    monkeypatch.setattr(srv, "_served_auth_mode", "multi")
    assert cli.main(["config", "init"]) == 0
    assert cli.main(["config", "set", "server.rpm", "120"]) == 0
    data = tomllib.loads(wet_config_path().read_text(encoding="utf-8"))
    assert data["server"]["rpm"] == 120
    assert "set server.rpm = 120" in capsys.readouterr().out
