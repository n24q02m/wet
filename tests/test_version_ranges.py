"""Version range resolution across npm, PyPI, Cargo and Go specifiers."""

from __future__ import annotations

import pytest

from wet.sources.version_ranges import (
    InvalidVersionRange,
    VersionResolution,
    infer_ecosystem,
    normalize_ecosystem,
    resolve_version,
)

NPM_CANDIDATES = [
    "0.0.1",
    "0.0.3",
    "0.0.4",
    "0.1.0",
    "0.2.3",
    "0.2.9",
    "0.3.0",
    "1.0.0",
    "1.2.0",
    "1.2.3-alpha.3",
    "1.2.3-alpha.7",
    "1.2.3-beta.2",
    "1.2.3-beta.4",
    "1.2.3",
    "1.2.4-beta.2",
    "1.2.9",
    "1.3.0",
    "1.9.9",
    "2.0.0-rc.1",
    "2.0.0",
    "2.3.4",
    "2.3.9",
    "2.4.0",
    "3.0.0",
    "3.4.5-alpha.9",
]


def _pick(spec: str, candidates: list[str], ecosystem: str | None) -> str | None:
    return resolve_version(spec, candidates, ecosystem).version


# ---------------------------------------------------------------------------
# npm (node-semver)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        # caret
        ("^1.2.3", "1.9.9"),
        ("^0.2.3", "0.2.9"),
        ("^0.0.3", "0.0.3"),
        ("^0.0", "0.0.4"),
        ("^0.x", "0.3.0"),
        ("^1.x", "1.9.9"),
        ("^1.2.x", "1.9.9"),
        ("^1.2.3-beta.2", "1.9.9"),
        ("^2", "2.4.0"),
        # tilde
        ("~1.2.3", "1.2.9"),
        ("~1.2", "1.2.9"),
        ("~1", "1.9.9"),
        ("~0.2.3", "0.2.9"),
        ("~>1.2", "1.2.9"),
        ("~ 1.2", "1.2.9"),
        # x-ranges
        ("*", "3.0.0"),
        ("x", "3.0.0"),
        ("1.x", "1.9.9"),
        ("1.2.X", "1.2.9"),
        ("1", "1.9.9"),
        ("1.2", "1.2.9"),
        # hyphen ranges
        ("1.2.3 - 2.3.4", "2.3.4"),
        ("1.2 - 2.3.4", "2.3.4"),
        ("1.2.3 - 2.3.3", "2.0.0"),
        ("1.2.3 - 2.3", "2.3.9"),
        ("1.2.3 - 2", "2.4.0"),
        ("0.0.1 - *", "3.0.0"),
        # primitive comparators
        (">=1.2.3 <2.0.0", "1.9.9"),
        (">1.2.3", "3.0.0"),
        (">= 1.2.3 < 1.3", "1.2.9"),
        ("<1.2.3", "1.2.0"),
        ("<=1.2.3", "1.2.3"),
        ("=1.2.3", "1.2.3"),
        ("v1.2.3", "1.2.3"),
        (">1", "3.0.0"),
        (">1.2", "3.0.0"),
        ("<1", "0.3.0"),
        ("<1.2", "1.0.0"),
        ("<=1.2", "1.2.9"),
        ("=1.2", "1.2.9"),
        (">=1", "3.0.0"),
        (">=*", "3.0.0"),
        ("<=*", "3.0.0"),
        ("=*", "3.0.0"),
        ("^*", "3.0.0"),
        ("~*", "3.0.0"),
        ("<=1", "1.9.9"),
        ("* - 2.3.4", "2.3.4"),
        ("1.2.3 || 9.9.9", "1.2.3"),
        # unions
        ("^0.2.3 || ^1.2.3", "1.9.9"),
        ("<1.0.0 || >=3.0.0", "3.0.0"),
        ("1.2.x || ", "3.0.0"),
        # prerelease rules: only on the same major.minor.patch tuple
        (">1.2.3-alpha.3", "3.0.0"),
        (">1.2.3-alpha.3 <1.2.3", "1.2.3-beta.4"),
        (">=1.2.3-alpha.3 <1.2.3-beta.0", "1.2.3-alpha.7"),
        (">=1.2.4-beta.0 <1.2.5", "1.2.4-beta.2"),
        ("~1.2.3-beta.2", "1.2.9"),
        ("2.0.0-rc.1", "2.0.0-rc.1"),
        (">=2.0.0-rc.0 <2.0.0", "2.0.0-rc.1"),
    ],
)
def test_npm_matrix(spec: str, expected: str) -> None:
    assert _pick(spec, NPM_CANDIDATES, "npm") == expected


@pytest.mark.parametrize(
    "spec",
    [
        ">=3.4.0 <3.5.0",  # 3.4.5-alpha.9 is excluded: no prerelease comparator
        "<0.0.1",
        ">*",
        "<*",
        "^4",
        ">3.4.5-alpha.9 <3.4.5-alpha.9",
    ],
)
def test_npm_no_match(spec: str) -> None:
    result = resolve_version(spec, NPM_CANDIDATES, "npm")
    assert result.version is None
    assert result.reason == "no_match"
    assert result.matched is False
    assert "available" in result.detail


def test_npm_prerelease_excluded_from_star_and_range() -> None:
    only_pre = ["1.0.0-beta.1", "1.0.0-beta.2"]
    assert _pick("^1.0.0", only_pre, "npm") is None
    assert _pick("*", only_pre, "npm") == "1.0.0-beta.2"
    assert _pick("^1.0.0-beta.1", only_pre, "npm") == "1.0.0-beta.2"


def test_npm_prerelease_precedence() -> None:
    # semver 11.4: numeric < alphanumeric, shorter set < longer when equal.
    candidates = [
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
    ]
    assert _pick(">=1.0.0-alpha <1.0.0-beta", candidates, "npm") == "1.0.0-alpha.beta"
    assert _pick(">=1.0.0-beta <1.0.0-rc", candidates, "npm") == "1.0.0-beta.11"
    assert _pick("<1.0.0-alpha.1 >=1.0.0-alpha", candidates, "npm") == "1.0.0-alpha"


@pytest.mark.parametrize(
    "spec",
    [
        ">=",
        "^",
        "^1.2.3.4",
        "^1.2-beta",
        "1.2.3 - ",
        ">=abc",
        "~1.2.3 ^",
        "a" * 300,
    ],
)
def test_npm_invalid_ranges(spec: str) -> None:
    result = resolve_version(spec, NPM_CANDIDATES, "npm")
    assert result.version is None
    assert result.reason == "invalid_range"
    assert result.detail


def test_build_metadata_is_ignored_and_unparseable_candidates_skipped() -> None:
    candidates = ["latest", "1.2.3+build.5", "main", "v1.4.0"]
    assert _pick("^1.2.0", candidates, "npm") == "v1.4.0"
    assert _pick("~1.2.0", candidates, "npm") == "1.2.3+build.5"


# ---------------------------------------------------------------------------
# PyPI (PEP 440 via packaging, Poetry constraint syntax)
# ---------------------------------------------------------------------------

PYPI_CANDIDATES = [
    "0.9",
    "0.110.0",
    "0.115.2",
    "1.0",
    "1.4.2",
    "1.4.9",
    "1.5.0",
    "1.9.0.post1",
    "2.0b1",
    "2.0",
    "2.1rc1",
    "2.1.dev3",
]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (">=0.110", "2.0"),
        (">=0.110,<1", "0.115.2"),
        (">=0.110, <1", "0.115.2"),
        ("~=1.4.2", "1.4.9"),
        ("~=1.4", "1.9.0.post1"),
        ("==1.4.*", "1.4.9"),
        ("!=2.0,>=1.5", "1.9.0.post1"),
        ("==1.0", "1.0"),
        ("==1.0.0", "1.0"),
        ("<2.0", "1.9.0.post1"),
        (">=2.1rc1", "2.1rc1"),
        (">=2.0b1,<2.1", "2.0"),
        ("===1.4.2", "1.4.2"),
        ("(>=1.0,<1.5)", "1.4.9"),
        (">=1.0,<1.5; python_version >= '3.8'", "1.4.9"),
        # Poetry syntax
        ("^1.4", "1.9.0.post1"),
        ("^1.4.2", "1.9.0.post1"),
        ("^0.110", "0.110.0"),
        ("^0.115.2", "0.115.2"),
        ("^0", "0.115.2"),
        ("~1.4", "1.4.9"),
        ("~1.4.2", "1.4.9"),
        ("~1", "1.9.0.post1"),
        ("1.4.2", "1.4.2"),
        ("1.4.*", "1.4.9"),
        ("*", "2.0"),
        (">= 1.0, < 1.5", "1.4.9"),
        (">=1.0 <1.5", "1.4.9"),
        ("=1.5.0", "1.5.0"),
        ("^0.9 || ^1.4", "1.9.0.post1"),
        ("^0.9 || *", "2.0"),
        ("<0.110 || >=2.1rc1", "2.1rc1"),
    ],
)
def test_pypi_matrix(spec: str, expected: str) -> None:
    assert _pick(spec, PYPI_CANDIDATES, "pypi") == expected


def test_pypi_prerelease_fallback_when_no_final_matches() -> None:
    # PEP 440: accept a prerelease when no final release satisfies the spec.
    assert _pick(">=2.0.5", PYPI_CANDIDATES, "pypi") == "2.1rc1"
    assert _pick(">=2.5", ["1.0", "3.0a1"], "pypi") == "3.0a1"
    # A union keeps prereleases out once any final release qualifies.
    assert _pick(">=0.9,<0.10 || >=2.5", ["0.9", "3.0a1"], "pypi") == "0.9"


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        (">=3", "no_match"),
        ("^4.0", "no_match"),
        ("=>1.0", "invalid_range"),
        (">=1.*", "invalid_range"),
        ("pkg @ https://example.invalid/pkg.whl", "invalid_range"),
        ("^", "invalid_range"),
        ("~", "invalid_range"),
        ("^abc", "invalid_range"),
    ],
)
def test_pypi_no_match_and_invalid(spec: str, reason: str) -> None:
    result = resolve_version(spec, PYPI_CANDIDATES, "pypi")
    assert result.version is None
    assert result.reason == reason


def test_pypi_skips_unparseable_candidates() -> None:
    assert _pick(">=1", ["latest", "not a version", "1.2"], "pypi") == "1.2"


# ---------------------------------------------------------------------------
# Cargo (semver crate requirement syntax)
# ---------------------------------------------------------------------------

CARGO_CANDIDATES = [
    "0.0.3",
    "0.0.4",
    "0.1.0",
    "0.2.3",
    "0.2.8",
    "1.0.0",
    "1.2.0",
    "1.2.3",
    "1.2.7",
    "1.3.0-alpha.1",
    "1.3.0",
    "1.40.0",
    "1.41.1",
    "2.0.0-beta.1",
    "2.0.0",
]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("1.2.1", "1.41.1"),  # bare version is a caret requirement
        ("1.40", "1.41.1"),
        ("^1.2.3", "1.41.1"),
        ("^0.2.3", "0.2.8"),
        ("^0.0.3", "0.0.3"),
        ("^0.0", "0.0.4"),
        ("^0", "0.2.8"),
        ("~1.2.3", "1.2.7"),
        ("~1.2", "1.2.7"),
        ("~1", "1.41.1"),
        ("*", "2.0.0"),
        ("1.*", "1.41.1"),
        ("1.2.*", "1.2.7"),
        ("=1.2.3", "1.2.3"),
        ("=1.2", "1.2.7"),
        (">=1.2, <1.5", "1.3.0"),
        (">= 1.2.0, < 1.3.0", "1.2.7"),
        ("> 1", "2.0.0"),
        ("<= 1.2", "1.2.7"),
        ("< 1", "0.2.8"),
        (">=1.3.0-alpha.0, <1.3.0", "1.3.0-alpha.1"),
        ("^2.0.0-beta.1", "2.0.0"),
        ("=2.0.0-beta.1", "2.0.0-beta.1"),
    ],
)
def test_cargo_matrix(spec: str, expected: str) -> None:
    assert _pick(spec, CARGO_CANDIDATES, "cargo") == expected


def test_cargo_prerelease_needs_same_tuple() -> None:
    # 1.3.0-alpha.1 satisfies the numeric bounds but no comparator names 1.3.0-*.
    assert _pick(">=1.2.9, <1.3.0", CARGO_CANDIDATES, "cargo") is None
    assert _pick("^2.0.0-beta.0", ["2.0.0-beta.1", "2.1.0-beta.1"], "cargo") == (
        "2.0.0-beta.1"
    )


@pytest.mark.parametrize(
    "spec",
    ["^1 || ^2", ">=1.2 <1.5", ">=", "~>1.2", "1.x.3"],
)
def test_cargo_invalid(spec: str) -> None:
    result = resolve_version(spec, CARGO_CANDIDATES, "cargo")
    assert result.reason == "invalid_range"
    assert result.version is None


@pytest.mark.parametrize(
    ("spec", "candidates", "expected"),
    [
        # An "x" inside the prerelease is not a wildcard: the bare
        # requirement stays a caret requirement.
        ("1.2.3-next.1", ["1.2.3-next.2", "1.2.4"], "1.2.4"),
        ("1.2.3-exp", ["1.2.3", "1.2.9"], "1.2.9"),
        ("1.2.3-next.1+x86", ["1.2.3-next.2", "1.2.4"], "1.2.4"),
    ],
)
def test_cargo_wildcard_check_ignores_prerelease_and_build(
    spec: str, candidates: list[str], expected: str
) -> None:
    result = resolve_version(spec, candidates, "cargo")
    assert result.reason == "range"
    assert result.version == expected


# ---------------------------------------------------------------------------
# Go (module version queries)
# ---------------------------------------------------------------------------

GO_CANDIDATES = [
    "v0.9.0",
    "v1.9.0",
    "v1.10.0",
    "v1.10.3",
    "v1.11.0-rc.1",
    "v1.11.0",
    "v2.0.0",
    "v2.1.0+incompatible",
    "v0.0.0-20230101000000-abcdefabcdef",
]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("v1.10.0", "v1.10.0"),  # exact pin wins
        ("1.10.0", "v1.10.0"),  # same version without the v prefix
        ("v1.9.5", "v1.11.0"),  # minimum within the same major
        ("v1.10", "v1.10.3"),  # prefix query
        ("v1", "v1.11.0"),
        (">=v1.10.0", "v2.1.0+incompatible"),
        (">=v1.10.0 <v1.11.0", "v1.10.3"),
        (">=v1.10.0,<v2.0.0", "v1.11.0"),
        ("<v1.10.0", "v1.9.0"),
        ("v0.8.0", "v0.9.0"),
        ("latest", "v2.1.0+incompatible"),
        ("v1.12.0 || v0.9.0", "v0.9.0"),
        ("v1.10,", "v1.10.3"),
    ],
)
def test_go_matrix(spec: str, expected: str) -> None:
    assert _pick(spec, GO_CANDIDATES, "go") == expected


def test_go_prefers_releases_then_falls_back_to_prereleases() -> None:
    assert _pick(">=v1.11.0-rc.0 <v1.12.0", GO_CANDIDATES, "go") == "v1.11.0"
    assert _pick(">v1.10.3 <v1.11.0", GO_CANDIDATES, "go") == "v1.11.0-rc.1"
    pseudo = "v0.0.0-20230101000000-abcdefabcdef"
    assert _pick(pseudo, GO_CANDIDATES, "go") == pseudo
    assert _pick(pseudo, ["v0.0.0-20230101000000-abcdefabcdef", "v0.2.0"], "go") == (
        "v0.0.0-20230101000000-abcdefabcdef"
    )


@pytest.mark.parametrize("spec", ["^v1.2.0", "~v1.2.0", ">=", ">=v1.2.3.4"])
def test_go_invalid(spec: str) -> None:
    result = resolve_version(spec, GO_CANDIDATES, "go")
    assert result.reason == "invalid_range"


# ---------------------------------------------------------------------------
# Shared behaviour
# ---------------------------------------------------------------------------


def test_exact_string_match_wins_over_range_semantics() -> None:
    result = resolve_version("latest", ["latest", "1.0.0"], "npm")
    assert result.version == "latest"
    assert result.reason == "exact"

    result = resolve_version("1.2.3", ["1.2.3", "1.9.0"], "cargo")
    assert result.version == "1.2.3"
    assert result.reason == "exact"


@pytest.mark.parametrize("spec", ["", "  ", "latest", None])
def test_any_spec_returns_highest_stable(spec: str | None) -> None:
    result = resolve_version(spec, ["1.0.0", "2.0.0-rc.1", "1.5.0"], "npm")
    assert result.version == "1.5.0"
    assert result.reason == "any"


def test_any_spec_falls_back_to_prerelease_then_first_candidate() -> None:
    assert _pick("", ["2.0.0-rc.1", "2.0.0-rc.2"], "npm") == "2.0.0-rc.2"
    assert _pick("", ["latest", "main"], "npm") == "latest"
    assert _pick("", ["2.0b1"], "pypi") == "2.0b1"
    assert _pick("", ["main"], "pypi") == "main"
    assert _pick("", ["1.0", "2.0"], "pypi") == "2.0"


def test_range_reason_and_dict_shape() -> None:
    result = resolve_version("^1.2.0", ["1.2.0", "1.3.0"], "npm")
    assert isinstance(result, VersionResolution)
    assert result.reason == "range"
    assert result.to_dict() == {
        "spec": "^1.2.0",
        "ecosystem": "npm",
        "version": "1.3.0",
        "matched": True,
        "reason": "range",
        "detail": "",
    }


@pytest.mark.parametrize("ecosystem", ["npm", "cargo", "go", "pypi"])
def test_four_part_pin_missing_from_candidates_is_no_match(ecosystem: str) -> None:
    result = resolve_version("1.2.3.4", ["1.0.0", "1.2.3"], ecosystem)
    assert result.reason == "no_match"
    assert result.version is None
    assert "available:" in result.detail

    assert resolve_version("v1.2.3.4", ["1.2.3"], ecosystem).reason == "no_match"
    hit = resolve_version("1.2.3.4", ["1.2.3.4", "1.2.3"], ecosystem)
    assert (hit.reason, hit.version) == ("exact", "1.2.3.4")


@pytest.mark.parametrize("ecosystem", ["rubygems", "packagist"])
def test_lockfile_ecosystems_without_grammar_fall_back_to_inference(
    ecosystem: str,
) -> None:
    # Gemfile.lock and composer.lock map to ecosystems with no range grammar;
    # the spec syntax picks one, and plain versions use the npm grammar.
    assert normalize_ecosystem(ecosystem) is None
    exact = resolve_version("1.2.0", ["1.2.0", "1.3.0"], ecosystem)
    assert (exact.reason, exact.version, exact.ecosystem) == ("exact", "1.2.0", "npm")
    caret = resolve_version("^1.2.0", ["1.2.0", "1.3.0"], ecosystem)
    assert (caret.reason, caret.version, caret.ecosystem) == ("range", "1.3.0", "npm")


def test_no_candidates() -> None:
    result = resolve_version("^1.0.0", [], "npm")
    assert result.reason == "no_candidates"
    assert result.version is None
    assert "no indexed versions" in result.detail


def test_no_match_detail_lists_available_versions() -> None:
    many = [f"1.{i}.0" for i in range(30)]
    result = resolve_version("^2.0.0", many, "npm")
    assert result.reason == "no_match"
    assert "1.29.0" in result.detail
    assert "more" in result.detail


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("npm", "npm"),
        ("Node", "npm"),
        ("yarn", "npm"),
        ("pnpm", "npm"),
        ("PyPI", "pypi"),
        ("python", "pypi"),
        ("pip", "pypi"),
        ("crates", "cargo"),
        ("crates.io", "cargo"),
        ("rust", "cargo"),
        ("cargo", "cargo"),
        ("go", "go"),
        ("golang", "go"),
        ("rubygems", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_ecosystem(name: str | None, expected: str | None) -> None:
    assert normalize_ecosystem(name) == expected


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("v1.10.0", "go"),
        (">=v1.2.0", "go"),
        ("~=1.4", "pypi"),
        ("==1.0", "pypi"),
        ("!=1.0", "pypi"),
        (">=1.0,<2", "pypi"),
        (">=1.0; python_version<'3.9'", "pypi"),
        ("^1.2.3", "npm"),
        ("1.x || 2.x", "npm"),
        ("", "npm"),
    ],
)
def test_infer_ecosystem(spec: str, expected: str) -> None:
    assert infer_ecosystem(spec) == expected


def test_unknown_ecosystem_falls_back_to_inference() -> None:
    result = resolve_version("~=1.4", ["1.4.0", "1.9.0", "2.0.0"], "rubygems")
    assert result.ecosystem == "pypi"
    assert result.version == "1.9.0"
    result = resolve_version("^1.0.0", ["1.4.0", "2.0.0"], None)
    assert result.ecosystem == "npm"
    assert result.version == "1.4.0"


def test_invalid_version_range_is_value_error() -> None:
    assert issubclass(InvalidVersionRange, ValueError)
