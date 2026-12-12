# search Tool Documentation

Search the web, academic papers, or library documentation.

## Actions

### search
Web search via the `SEARCH_BACKENDS` provider chain with runtime fallback. Unset, the chain is `tavily,keenable,firecrawl` (Tavily when `TAVILY_API_KEY` is set, then keyless KeenAble/Firecrawl APIs), ordered by `WET_ROUTER_POLICY` (`free` | `balanced` | `quality`) and protected by per-provider circuit breakers. Backends: `tavily` | `brave` | `exa` | `kagi` | `openrouter` (cloud, keyed) | `firecrawl` (key optional) | `keenable` (key optional) | `duckduckgo` | `startpage` (opt-in SERP scrapers; require `WET_ALLOW_SERP_SCRAPE=true`) | `searxng` (opt-in; set `SEARXNG_URL` to your own instance).

Set `SEARCH_BACKENDS=parallel` before starting wet to opt in to [Parallel MCP](https://docs.parallel.ai/integrations/mcp/quickstart), or add `parallel` to your existing chain. Its default Fast mode is keyless and rate-limited. wet sends the search text as an objective and focused keyword queries to `https://mcp.parallel.ai/mcp`, respecting standard HTTP proxy environment variables. Domain filters (including inline `site:` and `-site:`) are enforced on returned URLs. Language, time range and category are preferences; searches requiring a region skip this backend.

**Parameters:**
- `query` (required): Search query string
- `categories`: Search category - general, images, videos, files (default: general)
- `max_results`: Maximum results to return (default: 10)
- `time_range`: Filter by recency - day, week, month, year
- `language`: Search language code - en, vi, ja, etc. (auto-detected by default)
- `include_domains`: Only include results from these domains (max 5) - ["github.com", "stackoverflow.com"]
- `exclude_domains`: Exclude results from these domains (max 10) - ["pinterest.com"]

- `expand`: Enable LLM query expansion for broader coverage (default: false, requires LLM)
- `enrich`: Fetch actual page content for better snippets (default: false, adds 2-5s latency)
- `strategy`: How the query is planned - auto, plan, single (default: auto)
  - `auto`: one backend query. The query intent (lookup, howto, comparison, news, academic) is classified with local rules (no LLM, no cost) and sets the cache TTL. Vietnamese queries, typed with or without diacritics, are searched with language `vi` unless `language` is set, and Vietnamese sites (`.vn`, vnexpress.net, viblo.asia, vi.wikipedia.org, ...) get a small rank boost. Confident academic queries boost scholarly sites (arXiv, Semantic Scholar, PubMed, ...).
  - `plan`: as `auto`, plus the intent's multi-step plan, run concurrently and merged (up to 4 backend calls, so up to 4x the provider usage; with `refine=true` each refinement round adds one plain query, so up to 4 + 2 = 6 calls). A comparison adds a "vs" query and one query per item (`react vs vue` -> `react`, `vue`); news adds a recency filter from the date cue (`today`, `tonight`, `breaking` -> day; `this month` -> month; `this year` -> year; otherwise week, with the same cues in Vietnamese) unless `time_range` is set; academic uses the science category and adds a step restricted to scholarly domains unless `include_domains` is set; Vietnamese adds the query without diacritics, with restored diacritics, or with compound names respaced (`viet nam` / `vietnam`). Each result carries the `plan_step` that found it and the response lists every step under `plan`.
  - `single`: one plain query with the static TTL and no intent handling, as before this parameter existed.

  With `auto` and `plan` the response carries an `intent` block: `type`, `confidence` (0-1), `fallback`, the matched `signals`, `locale` (`vi-VN` for Vietnamese), `strategy` and `cache_ttl_seconds`. A plan where a step failed still returns what the other steps found, with the error under that step, but is not cached (`cache_ttl_seconds` 0), so the next call retries it. Boosted results carry `site_boost`; their `score` is unchanged.

Results are semantically reranked for better relevance. Duplicate URLs are normalized (tracking params stripped) and limited to 3 per domain.

Every response includes a `search_backend` trace with the requested and attempted
backend names, the selected backend, and a `fallback` result (`none`, `used`,
`exhausted`, or `unavailable`).

**Example:**
```json
{"action": "search", "query": "python web scraping tutorial", "max_results": 5}
{"action": "search", "query": "react hooks", "include_domains": ["react.dev"], "time_range": "month"}
{"action": "search", "query": "async python", "exclude_domains": ["w3schools.com"], "language": "en"}
{"action": "search", "query": "machine learning optimization", "expand": true, "enrich": true}
{"action": "search", "query": "so sánh react và vue", "strategy": "plan"}
```

---

### research
Academic and scientific search through the configured `SEARCH_BACKENDS` chain with `categories=science`; a `searxng` backend maps that to its science engines (Google Scholar, Semantic Scholar, arXiv, PubMed, CrossRef, BASE).

**Parameters:**
- `query` (required): Research query string
- `max_results`: Maximum results to return (default: 10)
- `time_range`: Filter by recency - day, week, month, year
- `language`: Search language code
- `include_domains`: Only include results from these domains
- `exclude_domains`: Exclude results from these domains

**Example:**
```json
{"action": "research", "query": "transformer attention mechanism", "max_results": 5}
```

**Returns:** Results include source_type (arxiv, google_scholar, semantic_scholar, pubmed, doi, academic).

---


### docs
Search library/framework documentation with auto-indexing. First call indexes docs into local FTS5 database; subsequent calls use cached index for instant results.

**Parameters:**
- `query` (required): What to search for in docs
- `library` (required): Library name (e.g., "react", "fastapi", "pytorch")
- `language`: Programming language for disambiguation (e.g., "python", "java", "rust"). Guides which registries to search and improves discovery for cross-language names. Supports: python/py, javascript/js/ts, rust/rs, go/golang, java, kotlin, csharp/c#, php, ruby, swift, c, cpp/c++, zig, dart, elixir, haskell, scala, and more.
- `version`: Specific version (default: latest)
- `limit`: Maximum results (default: 10)

**Discovery order:** llms.txt > npm/PyPI/crates.io registry > GitHub search > configured search chain fallback > Crawl4AI fetch.

**When to specify `language`:**
- Cross-language name collisions: "redis" (Python vs Node.js), "protobuf" (Python vs JS)
- Languages without registry: Java, C#, PHP, Ruby, C/C++, Swift, Zig
- Tools and system packages: "cmake", "boost", "openssl"

**Example:**
```json
{"action": "docs", "query": "how to create a router", "library": "fastapi"}
{"action": "docs", "query": "dependency injection", "library": "spring-boot", "language": "java"}
{"action": "docs", "query": "entity framework migrations", "library": "efcore", "language": "csharp"}
```

**Returns:** Relevant documentation chunks with title, content, URL, and relevance score.

---

### docs_resolve
Free-form library name → ranked list of resolved libraries. Returns `library_id`, `canonical_name`, `tier`, `homepage`, `github_url`, `latest_version`, etc. Useful when the agent wants to disambiguate `next` (Next.js) vs `nextflow` before calling `docs_query`.

**Parameters:**
- `query` (required): Library name (free-form, case-insensitive)
- `limit`: Max results (default: 10, smaller = stricter ranking)

**Example:**
```json
{"action": "docs_resolve", "query": "react"}
{"action": "docs_resolve", "query": "next", "limit": 3}
```

---

### docs_query
Version-aware library docs query honoring optional topic filter, project lock (Cabinets), and a 5000-token response cap.

**Parameters:**
- `query` (required): What to search for
- `library` (required): Library name OR `library_id` from `docs_resolve`
- `version`: Specific version or a version range (default: `latest`). Ranges follow the library's registry grammar: npm (`^18`, `~1.2`, `1.x`, `>=1 <2`, `1.0 - 2.0`, `||`), PEP 440 and Poetry for PyPI (`>=2,<3`, `~=2.1`, `^2.1`), Cargo (`1.2`, `>=1, <2`, `1.*`) and Go module queries (`v1.2`, `>=v1.2.0`). The highest indexed version that satisfies the range answers.
- `topic`: Section/topic filter (e.g. `useState`, `routing`)
- `project_path`: Absolute path to project root. When set AND no explicit `version` is given, the version pinned by a prior `docs_lock_project` call is used. On a multi-user server only the caller's own lock applies.
- `limit`: Max chunks (default: 10, also subject to 5000-token cap)

**Example:**
```json
{"action": "docs_query", "library": "react", "version": "18.0.0", "topic": "useState", "query": "how do I share state between components?"}
{"action": "docs_query", "library": "fastapi", "project_path": "/repo/my-api", "query": "dependency injection"}
```

For a version other than `latest` the response adds `resolved_version` (the indexed version that answered) and `version_resolution` (`spec`, `ecosystem`, `version`, `matched`, `reason` and `detail`; `reason` is `exact`, `range`, `any`, `no_match`, `invalid_range` or `no_candidates`). When no indexed version satisfies the range, or the range does not parse, `results` is empty and `message` says which.

When the requested library is not yet indexed, the action returns `status: "indexing_in_progress"` and starts a background Tier 2 ingestion (GitHub README + RTD/Docusaurus/Mintlify detection via the `hull_web` scraper). Retry shortly.

---

### docs_lock_project
Detect project manifests and all 12 ecosystem lockfiles at `project_path` (`pyproject.toml`, `uv.lock`, `poetry.lock`, `pdm.lock`, `requirements.txt`, `package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `go.mod`, `go.sum`, `Cargo.toml`, `Cargo.lock`, `Gemfile.lock`, `composer.lock`) and persist the locked library set into the Cabinets `project_context` table. Subsequent `docs_query` calls passing the same `project_path` honor the pinned versions automatically.

**Parameters:**
- `project_path` (required): Absolute path to project root.

**Example:**
```json
{"action": "docs_lock_project", "project_path": "/repo/my-app"}
```

**Returns:** Lock summary with `project_path`, `locked_libraries` (each `{id, name, version, ecosystem, indexed, resolved_version, resolution}`), `total`, `indexed`. A manifest pin may be a range (`^18.2.0`, `>=2,<3`); for indexed libraries it is resolved with the manifest's grammar (npm, PyPI, Cargo or Go) and `resolved_version` names the highest indexed version that satisfies it (`null` when none does).

**Multi-user server (`auth = "multi"`):** `project_path` and every manifest read there must resolve under one of the caller's `allowed_roots` in `users.toml`, after symlinks are followed. Otherwise the call returns `Error: project_path is outside the allowed roots for this user`, whether or not the path exists. The same rule applies to `docs_audit`. A user with no `allowed_roots` can use neither action.

---

### Importing docs (separate tool)
Docs that are not on a package registry (a git repository, a local directory or an OpenAPI 3.x / Swagger 2.0 spec) are imported with the `docs_import_source` tool, not with a `search` action, because the import writes to the docs store. See `help(tool_name="docs_import_source")`.

**Name clashes:** the docs store is keyed by `library` and `version` only. Importing with the default `version` (`latest`) and a `library` derived from the source replaces the chunks of a library of the same name that the `docs` action crawled, for example importing `https://github.com/facebook/react.git` overwrites the crawled `react@latest`. Pass an explicit `library` or `version` to keep both.

---

### docs_status
Inspect the local `docs.db` index summary (total libraries, version counts by status, total chunks, and recently indexed libraries).

**Example:**
```json
{"action": "docs_status"}
```

---

### docs_audit
Audit all detected project manifests and lockfiles at `project_path` against local indexed documentation coverage (`indexed`, `missing`, `stale`). On a multi-user server `project_path` must sit under the caller's `allowed_roots`, as for `docs_lock_project`.

**Parameters:**
- `project_path` (required): Absolute path to project root.

**Example:**
```json
{"action": "docs_audit", "project_path": "/repo/my-app"}
```

---

### similar
Find pages similar to a given URL. Extracts content from the source page, generates search keywords, and finds related pages through the configured search chain.

**Parameters:**
- `query` (required): URL of the source page (must start with http:// or https://)
- `max_results`: Maximum results to return (default: 10)

**Example:**
```json
{"action": "similar", "query": "https://example.com/interesting-article"}
```

**Note:** Requires LLM for keyword extraction. Falls back to page title if no LLM available.

---

## Caching

When `WET_CACHE=true` (default), search and research results are cached locally in two tiers: a size-bounded in-memory LRU in front of the SQLite cache. Reads check memory first, SQLite hits are promoted into memory, and writes go to both. After it expires, an entry is still served for one more TTL, marked `"stale": true`.

The TTL follows the query intent (`strategy` `auto` or `plan`):

| Intent | TTL |
|--------|-----|
| news | 5 minutes |
| lookup | 1 hour |
| howto, comparison | 6 hours |
| academic, documentation lookups | 7 days |

- Any `time_range` caps the TTL at 5 minutes.
- A low-confidence intent takes the shorter of its TTL and the fallback intent's.
- `strategy="single"`: 1 hour, or 5 minutes with `time_range`.
- research: 7 days, or 5 minutes with `time_range`.
- docs: Persistent FTS5 index (no TTL)
