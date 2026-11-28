# docs_import_source Tool Documentation

Import docs that are not on a package registry into the local docs store: a git repository, a local directory, or an OpenAPI 3.x / Swagger 2.0 spec. Once imported, `search(action="docs_query")` answers from them like any indexed library.

This tool writes. The import runs in the server process and replaces every chunk already stored for `library`/`version` in one transaction: when the import fails, the previous chunks stay as they were, and two imports of the same `library`/`version` running at once never leave both batches behind.

**Parameters:**
- `source` (required): One of
  - a git repository: a local clone path, an `https://` URL, an `ssh://` URL or an scp-like `git@host:org/repo.git` address. Append `#<branch-or-tag>` to pick a ref. Private repositories work through your own git credential helper or ssh agent; wet never stores, logs or echoes credentials, and a URL with embedded credentials is refused.
  - a local directory.
  - an OpenAPI/Swagger spec file or `https://` URL ending in `.json`, `.yaml` or `.yml`.
- `source_type`: Force the kind: `git`, `dir` or `openapi` (default: auto-detect).
- `library`: Library name to store under (default: derived from the source, such as the repository or directory name).
- `version`: Version label (default: `latest`).
- `include_globs` / `exclude_globs`: File globs for git and directory sources (default include: `*.md`, `*.mdx`, `*.markdown`, `*.rst`, `*.txt`; `.git`, `node_modules`, `.venv`, `venv` and `__pycache__` are always skipped).
- `split`: OpenAPI only: one document per `operation` (default) or per `tag`.

**Name clashes:** the docs store is keyed by `library` and `version` only. Importing with the default `version` (`latest`) and a `library` derived from the source replaces the chunks of a library of the same name that `search(action="docs")` crawled, for example importing `https://github.com/facebook/react.git` overwrites the crawled `react@latest`. Pass an explicit `library` (such as `react-repo`) or `version` to keep both.

**Example:**
```json
{"source": "https://github.com/org/repo.git#v2", "library": "my-lib", "version": "2.0.0"}
{"source": "/repo/docs", "include_globs": ["guides/**/*.md"]}
{"source": "/repo/openapi.yaml", "split": "tag"}
```

**Returns:** `status: "imported"`, `library`, `library_id`, `version`, `version_id`, `source_type`, `source` (credential-free), `ref`, `documents`, `chunks`, `skipped` (first 50 `{path, reason}`), `skipped_total`, `embedded`, and `keyword_only_reason` when no embedding backend is configured (the docs are still searchable by keyword).

**Limits and guards:** git sources are shallow-cloned into a temporary directory that is removed after the import (if a stopped git still holds a file there after 10 s, the server logs a warning naming the directory); only `https`, `ssh` and local transports are accepted, git does not follow redirects, and credential prompts are disabled. Remote hosts must resolve to public addresses unless `DOCS_IMPORT_ALLOW_PRIVATE=true`; a spec download re-checks that rule on every redirect hop. For an `https` git URL the host is resolved once, every address it returns is checked, and git connects only to those addresses (`http.curloptResolve`; this needs git 2.37 or newer, and an older git is refused), so a second DNS answer cannot send the clone to a private address. Two cases are not pinned: an `ssh` host is checked the same way but ssh resolves it again itself, and when git uses an HTTP proxy the proxy resolves the host. Local paths must sit inside `DOCS_IMPORT_ALLOWED_DIRS` (default: working directory and temp dir); symlinks and sensitive paths (keys, `.env`, credentials) are skipped. The clone asks the server to leave out every file over 2 MiB, and git, with every process it started, is stopped once the clone directory holds more than 256 MiB, after 120 s, or when the import is cancelled; a server without partial-clone support sends large files anyway, and they are skipped after the download. At most 2000 files, 2 MiB per file, 50 MiB in total and 10 MiB per spec are read.

**Multi-user servers:** the docs store is shared by every user of the server, so an import by one user would replace docs that every user reads. With `auth = "multi"` the tool refuses every source (local paths, git URLs and spec URLs) with one error, before the source is parsed or fetched. The tool goes by the auth mode the server started with, so restart the server after changing `auth`. The server operator can import on the host with `wet docs import-source`.
