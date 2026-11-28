"""Regression test: serverInfo.version reports wet's own version.

``server.py`` passes ``version=`` to ``MCPServer``; this test asserts the
server reports wet's version, not the mcp SDK's.
"""

from __future__ import annotations

import sys
from importlib.metadata import version


def test_serverinfo_reports_wet_version() -> None:
    from wet import server

    try:
        wet_version = version("n24q02m-wet")
    except Exception:
        wet_version = version("wet-mcp")
    server_version = server.mcp.version

    assert server_version == wet_version

    mcp_sdk_version = version("mcp")
    assert server_version != mcp_sdk_version, (
        "serverInfo.version must report wet's version, not the mcp SDK "
        f"version ({mcp_sdk_version})."
    )


def test_version_check_keeps_the_shared_server_module() -> None:
    """The check above leaves ``wet.server`` as every other test sees it.

    Test files bind ``from wet import server`` at collection time, while
    ``patch("wet.server.X")`` and the conftest fixtures resolve the module
    through ``sys.modules``. Swapping that entry makes every later patch miss
    the module those files call into.
    """
    import wet

    shared = sys.modules["wet.server"]

    test_serverinfo_reports_wet_version()

    assert sys.modules["wet.server"] is shared
    assert wet.server is shared
