"""Offline docs import into the local docs store.

Two entry points live here:

``import_docs_source``
    Index docs from a git repository (a local clone, or an https/ssh URL,
    private repositories included through the user's own git credential
    helper or SSH agent), a local directory, or an OpenAPI 3.x / Swagger 2.0
    spec (a file or an https URL) into the docs store. It backs the
    ``docs_import_source`` MCP tool and ``wet docs import-source``.
    Local paths must sit inside the allowed import directories, remote hosts
    must be public, URLs must not carry credentials, and file counts and
    sizes are capped.

``import_docs``
    Host-side rescue: import a Cloudflare D1 SQL export into a local docs.db.

Reads a user-provided plain-SQL export (D1 ``--export`` shape: ``PRAGMA
defer_foreign_keys=TRUE``, ``CREATE TABLE`` for the old PK schema, line-based
``INSERT`` statements) and materializes it as the local SQLite docs store that
:meth:`wet.db.DocsDB` opens. Runs entirely host-side; the server does not
need to be running, and no export data is ever committed to the repo.

Pipeline (``import_docs``):

1. refuse to clobber a non-empty target DB unless ``force`` (then unlink the
   db + ``-wal``/``-shm`` sidecars);
2. ``executescript`` the whole export in one shot;
3. bootstrap the CURRENT schema onto the imported DB by instantiating
   ``DocsDB`` (``IF NOT EXISTS`` tables + guarded ``ALTER`` columns + FTS5
   table/triggers); opened with ``embedding_dims=0`` so no vector table is
   created here — ``docs_reembed`` owns vector (re)population;
4. store_meta hygiene: delete the ``embedding_model``/``embedding_dims`` rows
   (both any rows that arrived in the export and the fresh stamp the DocsDB
   identity guard just wrote) so the next server open treats every vector as
   pending re-embed;
5. rebuild FTS5 (``INSERT INTO doc_chunks_fts(doc_chunks_fts)
   VALUES('rebuild')``) unless skipped;
6. hard count assertions on write (doc_chunks/libraries/versions — the
   proven receipt numbers; a D1 export can silently truncate, so the counts
   are the only trust anchor), then close, reopen a FRESH connection and
   read the counts back again + ``PRAGMA integrity_check`` + FTS row-count
   probe;
7. stamp alembic (``run_migrations_on_startup``: stamps baseline + upgrades,
   backing up first when a forward migration applies).
"""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from loguru import logger

# Proven receipt numbers of the D1 export this module exists to rescue.
# Asserted exactly; only the chunk count is overridable (``--expected-chunks``).
EXPECTED_CHUNKS = 49939
EXPECTED_LIBRARIES = 14
EXPECTED_VERSIONS = 8

# store_meta keys carrying the embedding identity. These are deleted on import
# so the B2 guard treats the imported vectors as pending re-embed; docs_reembed
# re-stamps them after backfilling.
_IDENTITY_KEYS = ("embedding_model", "embedding_dims")


def _delete_identity_rows(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM store_meta WHERE key IN (?, ?)", _IDENTITY_KEYS)


def _counts(conn: sqlite3.Connection) -> tuple[int, int, int]:
    chunks = conn.execute("SELECT COUNT(*) FROM doc_chunks").fetchone()[0]
    libraries = conn.execute("SELECT COUNT(*) FROM libraries").fetchone()[0]
    versions = conn.execute("SELECT COUNT(*) FROM versions").fetchone()[0]
    return chunks, libraries, versions


def _assert_counts(
    chunks: int, libraries: int, versions: int, expected_chunks: int
) -> None:
    if chunks != expected_chunks:
        raise RuntimeError(
            f"docs import count mismatch: doc_chunks={chunks} but expected "
            f"{expected_chunks}. The export may be truncated or the wrong "
            "file. Pass --expected-chunks N to override the chunk count "
            "(libraries/versions stay hard-asserted)."
        )
    if libraries != EXPECTED_LIBRARIES:
        raise RuntimeError(
            f"docs import count mismatch: libraries={libraries} but expected "
            f"{EXPECTED_LIBRARIES}."
        )
    if versions != EXPECTED_VERSIONS:
        raise RuntimeError(
            f"docs import count mismatch: versions={versions} but expected "
            f"{EXPECTED_VERSIONS}."
        )


def import_docs(
    sql_path: Path,
    db_path: Path | None = None,
    *,
    force: bool = False,
    expected_chunks: int = EXPECTED_CHUNKS,
    skip_fts: bool = False,
) -> dict:
    """Import a D1 SQL export into a local docs.db. Returns a summary dict."""
    start = time.monotonic()
    sql_path = Path(sql_path)
    if not sql_path.is_file():
        raise FileNotFoundError(f"export SQL not found: {sql_path}")

    from wet.config import settings

    target = Path(db_path) if db_path is not None else settings.get_db_path()
    if target.exists() and target.stat().st_size > 0:
        if not force:
            raise RuntimeError(
                f"refusing to overwrite existing non-empty docs db: {target} "
                "(pass --force to replace it)"
            )
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(str(target) + suffix)
            if sidecar.exists():
                sidecar.unlink()
                logger.info(f"removed existing file: {sidecar}")
    target.parent.mkdir(parents=True, exist_ok=True)

    logger.info(f"reading export: {sql_path}")
    sql_text = sql_path.read_text(encoding="utf-8")

    # 1-2. Materialize the export in one shot (the script carries
    # PRAGMA defer_foreign_keys=TRUE for its own insert ordering).
    conn = sqlite3.connect(str(target))
    try:
        conn.executescript(sql_text)
        conn.commit()
        # Hygiene pass 1: drop any identity rows that arrived in the export
        # BEFORE DocsDB opens the file — its dims guard would otherwise see
        # exported dims vs the bootstrap dims and refuse.
        _delete_identity_rows(conn)
        conn.commit()
    finally:
        conn.close()

    # 3. Bootstrap the CURRENT schema (IF NOT EXISTS + guarded ALTERs + FTS5
    # triggers). dims=0 -> no vector table; reembed owns vectors.
    from wet.db import DocsDB

    DocsDB(target)

    conn = sqlite3.connect(str(target))
    try:
        # Hygiene pass 2: the fresh-store guard just stamped embedding_dims=0;
        # wipe it so the next open re-stamps the REAL embedding identity only
        # after reembed has actually backfilled vectors.
        _delete_identity_rows(conn)
        conn.commit()

        # 5. FTS rebuild from the external-content table.
        has_fts = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='doc_chunks_fts'"
            ).fetchone()
            is not None
        )
        fts_rebuilt = False
        if has_fts and not skip_fts:
            logger.info("rebuilding doc_chunks_fts from doc_chunks")
            conn.execute("INSERT INTO doc_chunks_fts(doc_chunks_fts) VALUES('rebuild')")
            conn.commit()
            fts_rebuilt = True
        elif skip_fts:
            logger.warning(
                "--skip-fts given: doc_chunks_fts NOT rebuilt; docs keyword "
                "search will return nothing until a rebuild is run"
            )
        elif not has_fts:
            logger.warning(
                "doc_chunks_fts table absent after schema bootstrap; FTS "
                "rebuild skipped"
            )

        # 6a. Write-time count assertions (silent-truncation guard).
        chunks, libraries, versions = _counts(conn)
        _assert_counts(chunks, libraries, versions, expected_chunks)
    finally:
        conn.close()

    # 6b. Read back on a FRESH connection: counts must survive the close,
    # integrity must be ok, FTS rows must equal chunks after a rebuild.
    conn = sqlite3.connect(str(target))
    try:
        rb_chunks, rb_libraries, rb_versions = _counts(conn)
        _assert_counts(rb_chunks, rb_libraries, rb_versions, expected_chunks)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(
                f"docs db failed integrity_check after import: {integrity!r}"
            )
        fts_rows: int | None = None
        if fts_rebuilt:
            fts_rows = conn.execute("SELECT COUNT(*) FROM doc_chunks_fts").fetchone()[0]
            if fts_rows != rb_chunks:
                raise RuntimeError(
                    f"FTS rebuild mismatch: doc_chunks_fts has {fts_rows} rows "
                    f"but doc_chunks has {rb_chunks}"
                )
    finally:
        conn.close()

    # 7. Alembic stamp/upgrade (backs up before any forward migration; no-ops
    # when already at head or when the alembic dir is absent, e.g. wheel).
    from wet.migrations import run_migrations_on_startup

    run_migrations_on_startup(target)

    return {
        "chunks": rb_chunks,
        "libraries": rb_libraries,
        "versions": rb_versions,
        "fts_rows": fts_rows,
        "db_path": str(target),
        "elapsed_s": round(time.monotonic() - start, 1),
    }


# ---------------------------------------------------------------------------
# Source import: git repository, local directory, OpenAPI / Swagger spec
# ---------------------------------------------------------------------------

SOURCE_TYPES = ("git", "dir", "openapi")
DEFAULT_INCLUDE = ("*.md", "*.mdx", "*.markdown", "*.rst", "*.txt")
# Always pruned, on top of any caller-supplied exclude globs.
DEFAULT_EXCLUDE = (".git", "node_modules", ".venv", "venv", "__pycache__")
MAX_FILES = 2000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_SPEC_BYTES = 10 * 1024 * 1024
# The clone directory may hold at most this much; the clone is stopped past it.
MAX_CLONE_BYTES = 256 * 1024 * 1024
GIT_TIMEOUT = 120
_CLONE_POLL_S = 0.1
# A stopped clone's processes may hold files for a moment after the kill.
_CLONE_CLEANUP_WAIT_S = 10.0
_CLONE_CLEANUP_POLL_S = 0.05

_MAX_GLOBS = 50
_MAX_GLOB_LENGTH = 256
_MAX_SKIPPED_REPORTED = 50
_MAX_SCAN_ENTRIES = 200_000
_MIN_CHUNK_CHARS = 20
_MAX_FALLBACK_CHARS = 1500
_BINARY_SNIFF_BYTES = 8192
_SPEC_SUFFIXES = (".json", ".yaml", ".yml")
_SPEC_TIMEOUT_S = 30.0

_LIBRARY_RE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._/@+-]{0,99}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._~-]{0,63}$")
# scp-like git address: ``[user@]host:path``. A one-letter host is a Windows
# drive letter, never an ssh host, and is rejected by the caller.
_SCP_RE = re.compile(
    r"^(?:(?P<user>[A-Za-z0-9_][A-Za-z0-9._~-]{0,63})@)?"
    r"(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r":(?P<path>[^\s:][^\s]*)$"
)
_URL_USERINFO_RE = re.compile(r"(://)[^/\s@'\"]+@")
_BARE_USERINFO_RE = re.compile(r"(^|[\s'\"(])[^\s/@'\":]+:[^\s/@'\"]+@")
_MAX_REDACTED_CHARS = 500

# Environment variables that would point git at another repository than the
# temporary clone, or pop up an interactive password prompt.
_GIT_SCRUBBED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
)
_GIT_PROTOCOL = {"https": "https", "ssh": "ssh", "local": "file"}
# ``http.curloptResolve`` (git 2.37+) pins the checked address; an older git
# ignores the setting, so it is refused for https sources.
_MIN_PINNING_GIT = (2, 37)
_GIT_VERSION_RE = re.compile(rb"git version (\d+)\.(\d+)")
_HOST_REFUSED = (
    "host is private or unresolvable (set docs_import_allow_private to allow it)"
)

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]] | None]]


class SourceImportError(ValueError):
    """A docs source import was rejected or failed.

    The message is safe to show: it never carries credentials.
    """


@dataclass(frozen=True)
class _Source:
    kind: str  # git | dir | openapi
    transport: str  # local | https | ssh
    display: str  # sanitized source, safe to show and store
    base: str  # prefix for chunk URLs
    name_hint: str  # default library name before slugging
    path: Path | None = None  # local sources
    clone: str | None = None  # remote git address or spec URL
    host: str | None = None  # remote host, for the public-host check
    ref: str | None = None
    pin: str | None = None  # https git: ``host:port:addresses`` checked once


@dataclass(frozen=True)
class _Limits:
    max_files: int
    max_file_bytes: int
    max_total_bytes: int
    max_spec_bytes: int
    git_timeout: int
    max_clone_bytes: int = MAX_CLONE_BYTES


def _skip(skipped: list[dict[str, str]], path: str, reason: str) -> None:
    skipped.append({"path": path, "reason": reason})


async def import_docs_source(
    db: Any,
    source: str,
    *,
    source_type: str | None = None,
    library: str | None = None,
    version: str | None = "latest",
    include: Iterable[str] | str | None = None,
    exclude: Iterable[str] | str | None = None,
    split: str = "operation",
    embed: EmbedFn | None = None,
    allowed_dirs: Iterable[Path | str] | None = None,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
    max_spec_bytes: int = MAX_SPEC_BYTES,
    git_timeout: int = GIT_TIMEOUT,
    max_clone_bytes: int = MAX_CLONE_BYTES,
) -> dict[str, Any]:
    """Import docs from a git repo, a local directory or an OpenAPI spec.

    ``source`` is a local path (a directory, a git clone or a spec file), an
    https URL (a git repository, or a spec ending in .json/.yaml/.yml), an
    ``ssh://`` URL or an scp-like ``user@host:path`` git address. A git
    branch or tag is selected with a ``#ref`` suffix. ``source_type`` forces
    the kind when auto-detection is not wanted.

    The import replaces the chunks of ``library``/``version`` in the store.
    Raises :class:`SourceImportError` for every rejected input or failed
    fetch; those are all raised before the store is touched. The swap of the
    old chunks for the new ones is a single transaction: if it fails, the
    previous chunks of the version stay as they were (the library and version
    rows may already exist), and concurrent imports of the same version never
    leave both batches behind.
    """
    from wet.sources.docs.openapi import SPLIT_MODES

    if source_type is not None and source_type not in SOURCE_TYPES:
        raise SourceImportError(f"source_type must be one of {', '.join(SOURCE_TYPES)}")
    if split not in SPLIT_MODES:
        raise SourceImportError(f"split must be one of {', '.join(SPLIT_MODES)}")
    library = _validate_library(library)
    version = _validate_version(version)
    include_globs = _validate_globs(
        DEFAULT_INCLUDE if include is None else include, "include"
    )
    exclude_globs = [*DEFAULT_EXCLUDE, *_validate_globs(exclude or (), "exclude")]
    limits = _Limits(
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        max_spec_bytes=max_spec_bytes,
        git_timeout=git_timeout,
        max_clone_bytes=max_clone_bytes,
    )

    src = _classify(source, source_type, allowed_dirs)
    if src.transport != "local":
        src = await _check_public_host(src)

    skipped: list[dict[str, str]] = []
    if src.kind == "openapi":
        documents, chunks, name_hint = await _openapi_chunks(src, split, limits)
    else:
        # A cancelled import (Ctrl-C, a cancelled task) does not stop the
        # worker thread, so this event tells it to stop git.
        cancel = threading.Event()
        try:
            documents, chunks = await asyncio.to_thread(
                _file_chunks, src, include_globs, exclude_globs, limits, skipped, cancel
            )
        finally:
            cancel.set()
        name_hint = src.name_hint
    if not chunks:
        raise SourceImportError(
            "no documents matched the include globs (nothing was imported)"
        )

    name = library or _library_slug(name_hint)
    embeddings, reason = await _embed_chunks(chunks, embed)
    library_id, version_id = await asyncio.to_thread(
        _store_chunks,
        db,
        name,
        version,
        src.display,
        chunks,
        embeddings,
        documents,
        reason,
    )
    logger.info(
        f"docs import: {name}@{version} from {src.display}: {documents} "
        f"documents, {len(chunks)} chunks, {len(skipped)} skipped"
    )
    return {
        "status": "imported",
        "library": name,
        "library_id": library_id,
        "version": version,
        "version_id": version_id,
        "source_type": src.kind,
        "source": src.display,
        "ref": src.ref,
        "documents": documents,
        "chunks": len(chunks),
        "skipped": skipped[:_MAX_SKIPPED_REPORTED],
        "skipped_total": len(skipped),
        "embedded": embeddings is not None,
        "keyword_only_reason": reason,
    }


# -- option validation ------------------------------------------------------


def _validate_library(library: str | None) -> str | None:
    if library is None:
        return None
    if not _LIBRARY_RE.match(library):
        raise SourceImportError(
            "invalid library name: use letters, digits and . _ / @ + - "
            "(at most 100 characters)"
        )
    return library.lower()


def _validate_version(version: str | None) -> str:
    if version is None:
        return "latest"
    if not _VERSION_RE.match(version):
        raise SourceImportError(
            "invalid version: use letters, digits and . _ + - (at most 64 characters)"
        )
    return version


def _library_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._+-]+", "-", name).strip("-.+").lower()[:100]
    return slug or "imported-docs"


def _validate_globs(patterns: Iterable[str] | str, label: str) -> list[str]:
    items = [patterns] if isinstance(patterns, str) else list(patterns)
    if len(items) > _MAX_GLOBS:
        raise SourceImportError(f"too many {label} globs (at most {_MAX_GLOBS})")
    out: list[str] = []
    for pattern in items:
        if not isinstance(pattern, str) or not pattern.strip():
            raise SourceImportError(f"invalid {label} glob: use non-empty strings")
        if len(pattern) > _MAX_GLOB_LENGTH or "\x00" in pattern:
            raise SourceImportError(
                f"invalid {label} glob: longer than {_MAX_GLOB_LENGTH} "
                "characters or contains a NUL byte"
            )
        norm = pattern.strip().replace("\\", "/")
        if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
            raise SourceImportError(
                f"invalid {label} glob: patterns are relative to the source root"
            )
        if ".." in norm.split("/"):
            raise SourceImportError(f"invalid {label} glob: '..' is not allowed")
        out.append(norm)
    return out


def _validate_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    if (
        not _REF_RE.match(ref)
        or ref.startswith(("-", "/", "."))
        or ref.endswith(("/", ".", ".lock"))
        or ".." in ref
        or "//" in ref
        or "/." in ref
    ):
        # The ref is not echoed: it may be anything the caller pasted.
        raise SourceImportError("invalid git ref: use a branch or tag name")
    return ref


# -- source classification --------------------------------------------------


def _classify(
    source: str, source_type: str | None, allowed_dirs: Iterable[Path | str] | None
) -> _Source:
    raw = (source or "").strip()
    if not raw:
        raise SourceImportError(
            "source is required: a git URL, a local directory or an OpenAPI "
            "spec file/URL"
        )
    if raw.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SourceImportError(
            "unsupported source: it must not start with '-' or contain control "
            "characters"
        )
    if "://" in raw:
        return _classify_url(raw, source_type)
    if "::" in raw:
        raise SourceImportError(
            "unsupported source: git remote-helper syntax is not allowed"
        )

    base, ref = raw, None
    if not os.path.lexists(raw) and "#" in raw:
        base, _, ref = raw.rpartition("#")
    if ".." in Path(base).parts:
        raise SourceImportError("path must not contain '..' components")
    if os.path.lexists(base):
        return _classify_local(base, ref, source_type, allowed_dirs)

    scp = _SCP_RE.match(base)
    if scp and len(scp["host"]) > 1 and source_type in (None, "git"):
        user, host, path = scp["user"], scp["host"], scp["path"]
        repo_path = path.lstrip("/")
        web = f"ssh://{user + '@' if user else ''}{host}/{repo_path}"
        return _Source(
            kind="git",
            transport="ssh",
            display=base,
            base=_strip_git_suffix(web),
            name_hint=_last_segment(repo_path),
            clone=base,
            host=host,
            ref=_validate_ref(ref),
        )
    raise SourceImportError(f"source does not exist: {_redact(base)}")


def _classify_url(raw: str, source_type: str | None) -> _Source:
    try:
        parts = urlsplit(raw)
        username, password, host = parts.username, parts.password, parts.hostname
    except ValueError as exc:
        raise SourceImportError("source is not a valid URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("https", "ssh"):
        raise SourceImportError(
            f"unsupported URL scheme '{scheme[:20]}': use https (or ssh for git)"
        )
    if password is not None or (scheme == "https" and username is not None):
        raise SourceImportError(
            "URL must not embed credentials; configure a git credential helper "
            "or an SSH key instead"
        )
    if not host:
        raise SourceImportError("URL has no host")
    if host.startswith("-") or (username is not None and not _USER_RE.match(username)):
        raise SourceImportError("unsupported source: invalid host or user name")

    clean = urlunsplit((scheme, parts.netloc, parts.path, parts.query, ""))
    suffix = PurePosixPath(parts.path).suffix.lower()
    wants_spec = source_type == "openapi" or (
        source_type is None and scheme == "https" and suffix in _SPEC_SUFFIXES
    )
    if wants_spec:
        if scheme != "https":
            raise SourceImportError(
                "unsupported URL scheme for an OpenAPI spec: use https"
            )
        # A fragment never reaches the server, so it is simply dropped here.
        return _Source(
            kind="openapi",
            transport="https",
            display=clean,
            base=clean,
            name_hint=PurePosixPath(parts.path).stem,
            clone=clean,
            host=host,
        )
    if source_type == "dir":
        raise SourceImportError("a directory source must be a local path")
    return _Source(
        kind="git",
        transport=scheme,
        display=clean,
        base=_strip_git_suffix(clean),
        name_hint=_last_segment(parts.path),
        clone=clean,
        host=host,
        ref=_validate_ref(parts.fragment),
    )


def _classify_local(
    base: str,
    ref: str | None,
    source_type: str | None,
    allowed_dirs: Iterable[Path | str] | None,
) -> _Source:
    resolved = _resolve_allowed(Path(base), _allowed_dirs(allowed_dirs))
    if resolved.is_dir():
        if source_type == "openapi":
            raise SourceImportError(
                "an OpenAPI spec source must be a file or an https URL"
            )
        is_repo = (resolved / ".git").exists()
        if source_type == "git" and not is_repo:
            raise SourceImportError("source is not a git repository (no .git found)")
        kind = "git" if source_type != "dir" and is_repo else "dir"
    elif resolved.suffix.lower() in _SPEC_SUFFIXES and source_type in (None, "openapi"):
        kind = "openapi"
    elif source_type == "openapi":
        raise SourceImportError(
            "an OpenAPI spec source must be a .json, .yaml or .yml file"
        )
    else:
        raise SourceImportError(
            "source is a file but not a directory or an OpenAPI spec "
            "(.json, .yaml, .yml)"
        )
    if ref and kind != "git":
        raise SourceImportError("a '#ref' suffix is only supported for git sources")
    return _Source(
        kind=kind,
        transport="local",
        display=str(resolved),
        base=resolved.as_uri(),
        name_hint=resolved.stem if kind == "openapi" else resolved.name,
        path=resolved,
        ref=_validate_ref(ref),
    )


def _allowed_dirs(explicit: Iterable[Path | str] | None) -> list[Path]:
    from wet.config import settings

    if explicit is not None:
        dirs = [Path(d) for d in explicit]
    elif settings.docs_import_allowed_dirs.strip():
        dirs = [
            Path(d.strip())
            for d in settings.docs_import_allowed_dirs.split(",")
            if d.strip()
        ]
    else:
        # Same default as the local-file converter: the server's working
        # directory and the platform temp directory, never the whole home.
        dirs = [Path.cwd(), Path(tempfile.gettempdir())]
    return [d.resolve() for d in dirs]


def _resolve_allowed(path: Path, allowed: list[Path]) -> Path:
    from wet.security import (
        _is_root_or_system_dir,
        _is_sensitive_path,
        _is_server_config_path,
    )

    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SourceImportError(f"source does not exist: {_redact(str(path))}") from exc
    roots = [d for d in allowed if not _is_root_or_system_dir(d)]
    if not any(resolved == d or resolved.is_relative_to(d) for d in roots):
        raise SourceImportError(
            "path is outside the allowed import directories "
            "(set docs_import_allowed_dirs)"
        )
    if _is_sensitive_path(resolved) or _is_server_config_path(resolved):
        raise SourceImportError("refusing to import from a sensitive path")
    return resolved


def _strip_git_suffix(url: str) -> str:
    url = url.rstrip("/")
    return url[: -len(".git")] if url.endswith(".git") else url


def _last_segment(path: str) -> str:
    return PurePosixPath(_strip_git_suffix(path)).name


def _url_is_public(target: str, allow_private: bool = False) -> bool:
    from wet.security import is_safe_url

    return is_safe_url(target, allow_private=allow_private)


def _resolve_host(host: str) -> list[str]:
    """Every address ``host`` resolves to, in resolver order, each once."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _pin_entry(host: str, port: int, addresses: Iterable[str]) -> str:
    """A ``http.curloptResolve`` value: ``host:port:addr[,addr]``."""
    pinned = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
    return f"{host}:{port}:{pinned}"


async def _check_public_host(src: _Source) -> _Source:
    """Refuse private hosts; for https git, pin the addresses that were checked.

    git resolves the host again when it connects, so a name that answered
    with a public address for the check could answer with a private one for
    the clone. For https the checked addresses are handed to git through
    ``http.curloptResolve``; ssh resolves the host itself and is not pinned.
    """
    from wet.config import settings

    allow_private = settings.docs_import_allow_private
    host = src.host or ""
    if src.transport == "https":
        target = src.clone or ""
    else:
        target = f"https://[{host}]/" if ":" in host else f"https://{host}/"
    allowed = await asyncio.to_thread(
        _url_is_public, target, allow_private=allow_private
    )
    if not allowed:
        raise SourceImportError(_HOST_REFUSED)
    if src.kind != "git" or src.transport != "https" or _is_ip_literal(host):
        return src
    try:
        port = urlsplit(target).port or 443
    except ValueError:
        raise SourceImportError("source is not a valid URL") from None
    try:
        addresses = await asyncio.to_thread(_resolve_host, host)
    except OSError:
        addresses = []
    if not addresses or not (
        allow_private or all(_is_public_address(a) for a in addresses)
    ):
        raise SourceImportError(_HOST_REFUSED)
    return dataclasses.replace(src, pin=_pin_entry(host, port, addresses))


def _redact(text: str) -> str:
    """Mask credentials in URLs and cap the length of git error output."""
    text = _URL_USERINFO_RE.sub(r"\1***@", text)
    text = _BARE_USERINFO_RE.sub(r"\1***@", text)
    if len(text) > _MAX_REDACTED_CHARS:
        text = text[:_MAX_REDACTED_CHARS] + "..."
    return text


# -- globs ------------------------------------------------------------------


def _translate_glob(pattern: str) -> str:
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif (
            ch == "["
            and (end := pattern.find("]", i + 1)) != -1
            and pattern[i + 1 : end].lstrip("!")
        ):
            body = pattern[i + 1 : end]
            negate = body.startswith("!")
            body = body[1:] if negate else body
            escaped = "".join("\\" + c if c in "\\^[&~|" else c for c in body)
            out.append(f"[{'^' if negate else ''}{escaped}]")
            i = end + 1
        elif ch == "{" and (end := pattern.find("}", i + 1)) != -1:
            alternatives = pattern[i + 1 : end].split(",")
            out.append("(?:" + "|".join(_translate_glob(a) for a in alternatives) + ")")
            i = end + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def _glob_regex(pattern: str) -> re.Pattern[str]:
    compiled = _GLOB_CACHE.get(pattern)
    if compiled is None:
        compiled = re.compile(f"^{_translate_glob(pattern)}$", re.IGNORECASE)
        if len(_GLOB_CACHE) < 512:
            _GLOB_CACHE[pattern] = compiled
    return compiled


def _path_matches(rel: str, patterns: Iterable[str]) -> bool:
    """A pattern without '/' matches the file name; otherwise the whole path."""
    name = rel.rsplit("/", 1)[-1]
    return any(
        _glob_regex(p).match(rel if "/" in p else name) is not None for p in patterns
    )


def _excluded(rel: str, patterns: Iterable[str]) -> bool:
    """A pattern without '/' excludes any matching path component; otherwise the
    path itself or any of its parent directories."""
    parts = rel.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    for pattern in patterns:
        regex = _glob_regex(pattern)
        candidates = prefixes if "/" in pattern else parts
        if any(regex.match(c) for c in candidates):
            return True
    return False


# -- files: local directory and git -----------------------------------------


def _file_chunks(
    src: _Source,
    include: list[str],
    exclude: list[str],
    limits: _Limits,
    skipped: list[dict[str, str]],
    cancel: threading.Event | None = None,
) -> tuple[int, list[dict]]:
    if src.kind == "git":
        items = _collect_git(src, include, exclude, limits, skipped, cancel)
    else:
        items = _collect_dir(src.path or Path(), include, exclude, limits, skipped)

    documents = 0
    chunks: list[dict] = []
    for rel, data in items:
        if b"\x00" in data[:_BINARY_SNIFF_BYTES]:
            _skip(skipped, rel, "binary")
            continue
        text = data.decode("utf-8-sig", errors="replace")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        doc_chunks = _document_chunks(
            text,
            url=f"{src.base}/{quote(rel)}",
            title=rel,
            rst=rel.lower().endswith(".rst"),
        )
        if not doc_chunks:
            _skip(skipped, rel, "empty")
            continue
        documents += 1
        chunks.extend(doc_chunks)
    return documents, chunks


def _document_chunks(
    text: str,
    *,
    url: str,
    title: str,
    topic: str | None = None,
    rst: bool = False,
) -> list[dict]:
    from wet.sources.docs.chunking import chunk_markdown
    from wet.sources.docs.rst import _rst_to_markdown

    if rst:
        text = _rst_to_markdown(text)
    chunks = chunk_markdown(text, url=url, min_chunk_size=_MIN_CHUNK_CHARS)
    if not chunks:
        body = text.strip()
        if not body:
            return []
        # A page shorter than the chunker's minimum is still a page.
        chunks = [
            {
                "content": body[:_MAX_FALLBACK_CHARS],
                "title": "",
                "heading_path": "",
                "url": url,
                "chunk_index": 0,
            }
        ]
    for chunk in chunks:
        if not chunk.get("title"):
            chunk["title"] = title
        if topic:
            chunk["topic"] = topic
    return chunks


def _is_link(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(isjunction and isjunction(path))


def _within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _walk_dir(
    root: Path,
    include: list[str],
    exclude: list[str],
    max_files: int,
    skipped: list[dict[str, str]],
) -> list[tuple[str, Path]]:
    from wet.security import _is_sensitive_path, _is_server_config_path

    matched: list[tuple[str, Path]] = []
    scanned = 0
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(current)
        rel_dir = here.relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if not _excluded(prefix + name, exclude)
            and not _is_link(here / name)
            and _within(here / name, root)
        ]
        for name in sorted(filenames):
            scanned += 1
            if scanned > _MAX_SCAN_ENTRIES:
                raise SourceImportError("source tree is too large to scan")
            rel = prefix + name
            if _excluded(rel, exclude) or not _path_matches(rel, include):
                continue
            full = here / name
            if _is_link(full) or not _within(full, root):
                _skip(skipped, rel, "symlink")
                continue
            if _is_sensitive_path(Path(rel)) or _is_server_config_path(full):
                _skip(skipped, rel, "sensitive")
                continue
            matched.append((rel, full))
            if len(matched) > max_files:
                raise SourceImportError(
                    f"source has more than {max_files} files matching the include globs"
                )
    return matched


def _read_capped(path: Path, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes without following a symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        return handle.read(limit + 1)


def _collect_dir(
    root: Path,
    include: list[str],
    exclude: list[str],
    limits: _Limits,
    skipped: list[dict[str, str]],
) -> list[tuple[str, bytes]]:
    items: list[tuple[str, bytes]] = []
    total = 0
    for rel, full in _walk_dir(root, include, exclude, limits.max_files, skipped):
        try:
            data = _read_capped(full, limits.max_file_bytes)
        except OSError:
            _skip(skipped, rel, "unreadable")
            continue
        if len(data) > limits.max_file_bytes:
            _skip(skipped, rel, "too_large")
            continue
        total += len(data)
        _check_total(total, limits)
        items.append((rel, data))
    return items


def _check_total(total: int, limits: _Limits) -> None:
    if total > limits.max_total_bytes:
        raise SourceImportError(
            f"total size of matched files exceeds {limits.max_total_bytes} bytes"
        )


def _git_subcommand(args: list[str]) -> str:
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
        elif arg in ("-c", "-C"):
            skip_value = True
        elif not arg.startswith("-"):
            return arg
    return "command"


def _run_git(
    args: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str],
    timeout: float,
    stdin: bytes | None = None,
    watch: str | Path | None = None,
    max_bytes: int = 0,
    cancel: threading.Event | None = None,
) -> bytes:
    """Run git without a shell or a terminal; output is never logged.

    With ``watch``, git is stopped as soon as that directory holds more than
    ``max_bytes`` (the clone byte ceiling) or ``cancel`` is set, and nothing
    is returned.
    """
    sub = _git_subcommand(args)
    if watch is not None:
        _run_watched(
            ["git", *args],
            sub=sub,
            env=env,
            timeout=timeout,
            watch=watch,
            max_bytes=max_bytes,
            cancel=cancel,
        )
        return b""
    try:
        proc = subprocess.Popen(
            ["git", *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        raise SourceImportError("git is not installed or not on PATH") from None
    with proc:
        try:
            out, err = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            # On Windows the git on PATH can be a wrapper that runs the real
            # git, which killing the wrapper alone leaves running.
            _kill_process_tree(proc)
            raise SourceImportError(f"git {sub} timed out after {timeout}s") from None
    if proc.returncode != 0:
        detail = _redact(err.decode("utf-8", errors="replace").strip())
        raise SourceImportError(
            f"git {sub} failed: {detail or f'exit code {proc.returncode}'}"
        )
    return out


def _dir_bytes(root: str | Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass  # renamed or removed while git writes
    return total


def _run_watched(
    cmd: list[str],
    *,
    sub: str,
    env: dict[str, str],
    timeout: float,
    watch: str | Path,
    max_bytes: int,
    cancel: threading.Event | None = None,
) -> None:
    """Run ``cmd`` until it exits, ``timeout`` passes, ``watch`` outgrows the cap
    or ``cancel`` is set."""
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=err,
                stderr=err,
                # Own process group, so a stop reaches every process git starts.
                start_new_session=os.name != "nt",
            )
        except FileNotFoundError:
            raise SourceImportError("git is not installed or not on PATH") from None
        deadline = time.monotonic() + timeout
        while True:
            try:
                returncode: int | None = proc.wait(timeout=_CLONE_POLL_S)
            except subprocess.TimeoutExpired:
                returncode = None
            stop = None
            if _dir_bytes(watch) > max_bytes:
                stop = f"repository is larger than {max_bytes} bytes (the clone was stopped)"
            elif returncode is None and time.monotonic() >= deadline:
                stop = f"git {sub} timed out after {timeout}s"
            elif returncode is None and cancel is not None and cancel.is_set():
                stop = f"git {sub} was stopped: the import was cancelled"
            if stop is not None:
                if returncode is None:
                    _kill_process_tree(proc)
                raise SourceImportError(stop)
            if returncode is not None:
                break
        if returncode != 0:
            err.seek(0)
            detail = _redact(err.read().decode("utf-8", errors="replace").strip())
            raise SourceImportError(
                f"git {sub} failed: {detail or f'exit code {returncode}'}"
            )


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill git and every process it started, then reap git.

    Killing git alone leaves its helpers running (upload-pack, index-pack, the
    remote helper, and on Windows the real git behind the ``git.exe`` wrapper),
    and they keep writing to the clone directory.
    """
    if os.name == "nt":
        taskkill = os.path.join(
            os.environ.get("WINDIR", "C:\\Windows"), "System32", "taskkill.exe"
        )
        try:
            subprocess.run(  # nosec B603 - fixed argv, no shell
                [taskkill, "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass  # proc.kill() below still stops git itself
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # The group has already exited; macOS answers EPERM instead of
            # ESRCH once only zombies are left in it.
            pass
    proc.kill()
    proc.wait()


def _remove_clone_dir(path: str) -> None:
    """Delete a clone directory, waiting for a stopped git to let go of it.

    A killed process holds its files until the system has torn it down, and
    Windows refuses to delete an open file; git also makes its packs
    read-only. This runs after the import has finished either way, so it
    logs a warning instead of raising.
    """
    deadline = time.monotonic() + _CLONE_CLEANUP_WAIT_S
    while os.path.lexists(path):
        try:
            for dirpath, _dirs, files in os.walk(path):
                for name in files:
                    file = os.path.join(dirpath, name)
                    if os.path.islink(file):
                        continue  # chmod would change the link's target
                    try:
                        os.chmod(file, stat.S_IREAD | stat.S_IWRITE)
                    except OSError:
                        pass  # removed meanwhile, or the delete below reports it
            shutil.rmtree(path)
        except OSError as exc:
            if time.monotonic() >= deadline:
                logger.warning(
                    f"docs import: clone dir {path} could not be removed "
                    f"({type(exc).__name__})"
                )
                return
            time.sleep(_CLONE_CLEANUP_POLL_S)


def _git_config_get(key: str, env: dict[str, str]) -> str:
    try:
        out = _run_git(
            ["config", "--get", key], cwd=tempfile.gettempdir(), env=env, timeout=10
        )
    except SourceImportError:
        return ""
    return out.decode("utf-8", errors="replace").strip()


def _git_env(transport: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_SCRUBBED_ENV}
    # Never wait on a prompt: credentials come from the user's credential
    # helper or SSH agent, or the clone fails.
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_ALLOW_PROTOCOL"] = _GIT_PROTOCOL[transport]
    if (
        transport == "ssh"
        and not env.get("GIT_SSH_COMMAND")
        and not env.get("GIT_SSH")
        and not _git_config_get("core.sshCommand", env)
    ):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


def _require_pinning_git(env: dict[str, str], timeout: float) -> None:
    out = _run_git(["--version"], env=env, timeout=timeout)
    found = _GIT_VERSION_RE.search(out)
    if not found or (int(found[1]), int(found[2])) < _MIN_PINNING_GIT:
        raise SourceImportError(
            "git 2.37 or newer is needed to import from an https URL (older git "
            "cannot pin the checked host address)"
        )


def _collect_git(
    src: _Source,
    include: list[str],
    exclude: list[str],
    limits: _Limits,
    skipped: list[dict[str, str]],
    cancel: threading.Event | None = None,
) -> list[tuple[str, bytes]]:
    """Shallow bare clone into a temp dir, then read matching blobs from HEAD.

    Nothing from the repository is checked out, so its symlinks, hooks and
    submodules never touch the filesystem. The clone asks the server to leave
    out every blob over the file cap (a server without filter support sends
    them anyway) and is stopped once the clone directory outgrows
    ``max_clone_bytes``; after it, git reads only what was downloaded.
    """
    env = _git_env(src.transport)
    clone_url = src.clone or (src.path or Path()).as_uri()
    pin: list[str] = []
    if src.pin:
        _require_pinning_git(env, limits.git_timeout)
        pin = ["-c", f"http.curloptResolve={src.pin}"]
    tmp = tempfile.mkdtemp(prefix="wet-docs-import-")
    try:
        args = ["-c", "http.followRedirects=false", *pin]
        args += ["clone", "--bare", "--quiet", "--depth", "1", "--single-branch"]
        # blob:limit=<n> leaves out blobs of n bytes or more.
        args += [f"--filter=blob:limit={limits.max_file_bytes + 1}"]
        if src.ref:
            args += ["--branch", src.ref]
        _run_git(
            [*args, "--", clone_url, tmp],
            env=env,
            timeout=limits.git_timeout,
            watch=tmp,
            max_bytes=limits.max_clone_bytes,
            cancel=cancel,
        )
        git_dir = f"--git-dir={tmp}"
        # A blob the filter left out is never fetched on demand: ls-tree runs
        # without sizes (trees only), sizes come from the local objects.
        local = {**env, "GIT_NO_LAZY_FETCH": "1"}
        listing = _run_git(
            [git_dir, "ls-tree", "-r", "-z", "HEAD"],
            env=local,
            timeout=limits.git_timeout,
        )
        sizes = _object_sizes(
            _run_git(
                [
                    git_dir,
                    "cat-file",
                    "--batch-all-objects",
                    "--batch-check=%(objectname) %(objectsize)",
                ],
                env=local,
                timeout=limits.git_timeout,
            )
        )
        wanted = _select_tree_entries(listing, sizes, include, exclude, limits, skipped)
        if not wanted:
            return []
        blobs = _run_git(
            [git_dir, "cat-file", "--batch"],
            env=local,
            timeout=limits.git_timeout,
            stdin=b"".join(oid + b"\n" for _, oid in wanted),
        )
        contents = _parse_cat_file_batch(blobs, len(wanted))
    finally:
        _remove_clone_dir(tmp)
    return [(rel, data) for (rel, _), data in zip(wanted, contents, strict=True)]


def _object_sizes(batch: bytes) -> dict[bytes, int]:
    """Parse ``cat-file --batch-check='%(objectname) %(objectsize)'`` output."""
    sizes: dict[bytes, int] = {}
    for line in batch.splitlines():
        oid, _, size = line.partition(b" ")
        if size.isdigit():
            sizes[oid] = int(size)
    return sizes


def _select_tree_entries(
    listing: bytes,
    sizes: dict[bytes, int],
    include: list[str],
    exclude: list[str],
    limits: _Limits,
    skipped: list[dict[str, str]],
) -> list[tuple[str, bytes]]:
    """Parse ``ls-tree -r -z`` output into ``(path, blob id)`` pairs.

    A blob missing from ``sizes`` was left out by the clone filter: it is
    over the file cap.
    """
    from wet.security import _is_sensitive_path

    wanted: list[tuple[str, bytes]] = []
    matched = 0
    total = 0
    for entry in listing.split(b"\0"):
        meta, _, raw_path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) != 3:
            continue
        mode, _type, oid = fields
        rel = raw_path.decode("utf-8", errors="replace")
        if _excluded(rel, exclude) or not _path_matches(rel, include):
            continue
        matched += 1
        if matched > limits.max_files:
            raise SourceImportError(
                f"source has more than {limits.max_files} files matching the "
                "include globs"
            )
        if mode == b"160000":
            _skip(skipped, rel, "submodule")
        elif mode == b"120000":
            _skip(skipped, rel, "symlink")
        elif _is_sensitive_path(Path(rel)):
            _skip(skipped, rel, "sensitive")
        elif (size := sizes.get(oid)) is None or size > limits.max_file_bytes:
            _skip(skipped, rel, "too_large")
        else:
            total += size
            _check_total(total, limits)
            wanted.append((rel, oid))
    return wanted


def _parse_cat_file_batch(data: bytes, count: int) -> list[bytes]:
    """Split ``git cat-file --batch`` output (``<oid> <type> <size>\\n<data>\\n``)."""
    out: list[bytes] = []
    pos = 0
    for _ in range(count):
        newline = data.find(b"\n", pos)
        header = data[pos:newline].split() if newline != -1 else []
        if len(header) != 3 or not header[2].isdigit():
            raise SourceImportError("git cat-file returned unexpected output")
        size = int(header[2])
        start = newline + 1
        out.append(data[start : start + size])
        pos = start + size + 1
    return out


# -- OpenAPI ----------------------------------------------------------------


async def _openapi_chunks(
    src: _Source, split: str, limits: _Limits
) -> tuple[int, list[dict], str]:
    from wet.sources.docs.openapi import (
        OpenAPIError,
        parse_spec,
        render_spec,
        spec_title,
    )

    if src.path is not None:
        raw = await asyncio.to_thread(_read_spec_file, src.path, limits.max_spec_bytes)
    else:
        raw = await _fetch_spec(src.clone or "", limits.max_spec_bytes)

    def _render() -> tuple[int, list[dict], str]:
        spec = parse_spec(raw)
        docs = render_spec(spec, split, max_operations=limits.max_files)
        chunks: list[dict] = []
        for doc in docs:
            chunks.extend(
                _document_chunks(
                    doc.markdown,
                    url=f"{src.base}#{doc.anchor}",
                    title=doc.title,
                    topic=doc.topic,
                )
            )
        return len(docs), chunks, spec_title(spec)

    try:
        documents, chunks, title = await asyncio.to_thread(_render)
    except OpenAPIError as exc:
        raise SourceImportError(str(exc)) from None
    return documents, chunks, title or src.name_hint


def _read_spec_file(path: Path, limit: int) -> bytes:
    try:
        raw = _read_capped(path, limit)
    except OSError as exc:
        raise SourceImportError("could not read the spec file") from exc
    if len(raw) > limit:
        raise SourceImportError(f"spec is larger than {limit} bytes")
    return raw


def _http_client(**kwargs: Any) -> Any:
    from wet.config import settings
    from wet.security import safe_httpx_client

    return safe_httpx_client(allow_private=settings.docs_import_allow_private, **kwargs)


async def _fetch_spec(url: str, limit: int) -> bytes:
    import httpx

    buffer = bytearray()
    try:
        async with _http_client(
            timeout=httpx.Timeout(_SPEC_TIMEOUT_S), follow_redirects=True
        ) as client:
            async with client.stream("GET", url) as response:
                if not response.is_success:
                    raise SourceImportError(
                        f"could not fetch the spec: HTTP {response.status_code}"
                    )
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise SourceImportError(f"spec is larger than {limit} bytes")
                async for piece in response.aiter_bytes():
                    buffer.extend(piece)
                    if len(buffer) > limit:
                        raise SourceImportError(f"spec is larger than {limit} bytes")
    except httpx.HTTPError as exc:
        raise SourceImportError(
            f"could not fetch the spec: {type(exc).__name__}"
        ) from None
    return bytes(buffer)


# -- embedding and storage --------------------------------------------------


def _embed_text(chunk: dict) -> str:
    # Same shape as the crawler's index pass, so vectors are comparable.
    parts = []
    if chunk.get("title"):
        parts.append(chunk["title"])
    if chunk.get("heading_path") and chunk.get("heading_path") != chunk.get("title"):
        parts.append(chunk["heading_path"])
    parts.append(chunk["content"])
    return " | ".join(parts)[:2000]


async def _embed_chunks(
    chunks: list[dict], embed: EmbedFn | None
) -> tuple[list[list[float]] | None, str | None]:
    count = len(chunks)
    prefix = f"indexed keyword-only: {count} chunks stored WITHOUT vectors"
    if embed is None:
        return None, f"{prefix} (no embedder)"
    try:
        vectors = await embed([_embed_text(c) for c in chunks])
    except Exception as exc:
        logger.warning(f"docs import: embedding failed ({type(exc).__name__})")
        return None, f"{prefix} (embedding failed: {type(exc).__name__})"
    if vectors is None:
        return None, f"{prefix} (embedding unavailable)"
    if len(vectors) != count:
        return None, (
            f"{prefix} (embedding returned {len(vectors)} vectors for {count} chunks)"
        )
    return vectors, None


def _store_chunks(
    db: Any,
    library: str,
    version: str,
    display: str,
    chunks: list[dict],
    embeddings: list[list[float]] | None,
    documents: int,
    reason: str | None,
) -> tuple[str, str]:
    from wet.db import INDEX_STATE_DONE

    library_id = db.upsert_library(name=library)
    version_id = db.upsert_version(
        library_id=library_id, version=version, docs_url=display
    )
    db.replace_version_chunks(
        version_id=version_id,
        library_id=library_id,
        chunks=chunks,
        embeddings=embeddings,
    )
    db.mark_version_indexed(version_id, documents, len(chunks))
    db.mark_library_indexed(library_id)
    db.set_index_state(version_id, INDEX_STATE_DONE, reason)
    return library_id, version_id
