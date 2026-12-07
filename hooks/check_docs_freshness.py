#!/usr/bin/env python3
"""SessionStart hook -- warn when Tier 1 docs libraries are >7 days stale.

Cross-platform replacement for SessionStart_check_docs_freshness.sh.
Advisory only: prints a warning to stderr when stale and always exits 0.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

STALE_AFTER_SECONDS = 7 * 24 * 60 * 60


def _resolve_db_path() -> Path | None:
    env_path = os.environ.get("WET_DOCS_DB_PATH")
    if env_path:
        candidate = Path(env_path)
        return candidate if candidate.is_file() else None

    home = Path.home()
    n24_home = os.environ.get("N24Q02M_HOME")
    candidates = []
    if n24_home:
        candidates.append(Path(n24_home) / "wet" / "docs.db")
    candidates.extend(
        (
            home / ".n24q02m" / "wet" / "docs.db",
            home / ".wet" / "docs.db",
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def main() -> int:
    db_path = _resolve_db_path()
    if db_path is None:
        return 0

    cutoff = int(time.time()) - STALE_AFTER_SECONDS
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM libraries "
                "WHERE tier = 1 AND (last_indexed_at IS NULL OR last_indexed_at < ?)",
                (cutoff,),
            ).fetchone()
    except sqlite3.Error:
        return 0

    stale = int(row[0]) if row else 0
    if stale > 0:
        print(f"wet: {stale} Tier 1 libraries are >7 days stale.", file=sys.stderr)
        print(
            "Refresh suggestion:  config(action='docs_reindex', key='<library>') per stale library",
            file=sys.stderr,
        )
        print("  or run:  uv run python scripts/build_tier1_index.py", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
