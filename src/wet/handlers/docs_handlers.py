"""Docs status and project dependency audit handlers (WET-17, WET-26, WET-41)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wet.security import OutsideCallerRoots
from wet.sources.project_lock import docs_audit, docs_status

if TYPE_CHECKING:
    from hull_core.auth.users import PathScope


async def handle_docs_status(docs_db: Any) -> dict[str, Any]:
    """Return local docs index summary across libraries, versions, and chunks."""
    if docs_db is None:
        return {"error": "Error: Docs database not initialized"}
    return await asyncio.to_thread(docs_status, docs_db)


async def handle_docs_audit(
    docs_db: Any,
    project_path: str | None,
    *,
    sub: str = "default",
    scope: PathScope | None = None,
) -> dict[str, Any]:
    """Audit project manifests and lockfiles against the local docs database.

    ``scope`` is the caller on a multi-user server: only a project under its
    allowed_roots is read.
    """
    if not project_path:
        return {
            "error": (
                "Error: project_path is required for docs_audit. "
                'Example: search(action="docs_audit", project_path="/repo/my-app")'
            )
        }
    if docs_db is None:
        return {"error": "Error: Docs database not initialized"}
    try:
        return await asyncio.to_thread(
            docs_audit, docs_db, Path(project_path), sub=sub, scope=scope
        )
    except OutsideCallerRoots as exc:
        return {"error": f"Error: {exc}"}
    except FileNotFoundError as exc:
        return {"error": f"Error: project_path does not exist: {exc}"}


MULTI_USER_IMPORT_DISABLED = (
    "Error: docs_import_source is disabled on a multi-user server (auth=multi): "
    "the docs store is shared by all users, so an import would replace docs "
    "that every user reads. The server operator can import with "
    "`wet docs import-source`."
)


async def handle_docs_import_source(
    docs_db: Any, source: str | None, *, multi_user: bool = False, **kwargs: Any
) -> dict[str, Any]:
    """Import docs from a git repo, a local directory or an OpenAPI spec.

    ``multi_user`` refuses every source before it is parsed or fetched.
    """
    if multi_user:
        return {"error": MULTI_USER_IMPORT_DISABLED}
    if not source:
        return {
            "error": (
                "Error: source is required for docs_import_source. Example: "
                'docs_import_source(source="https://github.com/org/repo.git")'
            )
        }
    if docs_db is None:
        return {"error": "Error: Docs database not initialized"}
    from wet.docs_import import SourceImportError, import_docs_source

    try:
        return await import_docs_source(docs_db, source, **kwargs)
    except SourceImportError as exc:
        return {"error": f"Error: {exc}"}
