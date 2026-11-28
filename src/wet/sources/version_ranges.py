"""Version range resolution for npm, PyPI, Cargo and Go specifiers.

``resolve_version(spec, candidates, ecosystem)`` picks the highest candidate
that satisfies ``spec`` under the rules of the named ecosystem and reports
why, so a caller can tell "no indexed version matches" apart from "the range
itself is malformed".

Supported syntax:

* ``npm`` follows node-semver: comparators (``<``, ``<=``, ``>``, ``>=``,
  ``=``), caret, tilde (``~`` and ``~>``), x-ranges (``1.x``, ``1.2.*``,
  partial versions), hyphen ranges (``1.2.3 - 2.3``) and ``||`` unions.
* ``pypi`` follows PEP 440 through ``packaging``, plus the Poetry constraint
  syntax (``^1.2``, ``~1.2``, bare versions, ``*``, ``||``). Environment
  markers after ``;`` are ignored; direct URL references are rejected.
* ``cargo`` follows the Cargo requirement syntax: comma-separated
  comparators, a bare version means a caret requirement, wildcards ``*``,
  ``1.*`` and ``1.2.*``.
* ``go`` follows module version queries: a full version is the minimum
  within its major version, a partial version is a prefix query
  (``v1.2`` means the latest ``v1.2.x``), comparators may be separated by
  spaces or commas, and ``||`` unions are accepted.

Prerelease rules: npm and Cargo only admit a prerelease version when some
comparator in the same set names a prerelease of the same
``major.minor.patch``. PyPI admits prereleases when the specifier names one
or when no final release matches. Go prefers releases and falls back to
prereleases that satisfy the bounds when no release does.

Shared rules, applied before range matching:

* a candidate equal to the spec string wins (``reason="exact"``); a bare
  full version also matches a candidate that differs only by a ``v`` prefix
  or build metadata;
* an empty spec, ``latest``, ``*`` or ``x`` selects the highest stable
  candidate (``reason="any"``), then the highest prerelease, then the first
  candidate as given, so callers should pass candidates newest first.

Candidates that do not parse as versions are skipped by range matching.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

ECOSYSTEMS: tuple[str, ...] = ("npm", "pypi", "cargo", "go")

_ALIASES: dict[str, str] = {
    "npm": "npm",
    "node": "npm",
    "nodejs": "npm",
    "js": "npm",
    "javascript": "npm",
    "typescript": "npm",
    "yarn": "npm",
    "pnpm": "npm",
    "bun": "npm",
    "pypi": "pypi",
    "python": "pypi",
    "pip": "pypi",
    "py": "pypi",
    "cargo": "cargo",
    "crates": "cargo",
    "crates.io": "cargo",
    "rust": "cargo",
    "go": "go",
    "golang": "go",
}

# Specs longer than this are rejected before any regex runs on them.
MAX_SPEC_LENGTH = 256

# How many available versions a ``no_match`` detail lists.
_DETAIL_VERSIONS = 10

_ANY_SPECS = frozenset({"", "latest", "*", "x", "X"})


class InvalidVersionRange(ValueError):
    """A version range that cannot be parsed for its ecosystem."""


@dataclass(frozen=True)
class VersionResolution:
    """Outcome of resolving a version spec against candidate versions.

    ``reason`` is one of ``exact``, ``range``, ``any``, ``no_match``,
    ``invalid_range`` or ``no_candidates``.
    """

    spec: str
    ecosystem: str
    version: str | None
    reason: str
    detail: str = ""

    @property
    def matched(self) -> bool:
        return self.version is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "ecosystem": self.ecosystem,
            "version": self.version,
            "matched": self.matched,
            "reason": self.reason,
            "detail": self.detail,
        }


def normalize_ecosystem(name: str | None) -> str | None:
    """Map a registry or ecosystem name to ``npm``/``pypi``/``cargo``/``go``."""
    if not name:
        return None
    return _ALIASES.get(name.strip().lower())


_GO_HINT_RE = re.compile(r"^(?:[<>]=?|=)?\s*v\d")


def infer_ecosystem(spec: str) -> str:
    """Guess the ecosystem from the spec syntax when the caller has none."""
    s = (spec or "").strip()
    if _GO_HINT_RE.match(s):
        return "go"
    if any(op in s for op in ("~=", "==", "!=")) or ";" in s or "," in s:
        return "pypi"
    return "npm"


# ---------------------------------------------------------------------------
# Semver core shared by npm, Cargo and Go
# ---------------------------------------------------------------------------

_IDENT = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_FULL_RE = re.compile(
    rf"^[v=]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-({_IDENT}))?(?:\+{_IDENT})?$"
)
_PARTIAL_RE = re.compile(
    r"^v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?"
    rf"(?:-({_IDENT}))?(?:\+{_IDENT})?$"
)
_BARE_FULL_RE = re.compile(rf"^[v=]?\d+\.\d+\.\d+(?:-{_IDENT})?(?:\+{_IDENT})?$")
# A pin with four or more numeric parts (1.2.3.4) is not semver, but it is a
# real version string for some packages: it can only match a candidate exactly.
_BARE_LONG_RE = re.compile(r"^[v=]?\d+(?:\.\d+){3,}$")


@dataclass(frozen=True)
class _Semver:
    major: int
    minor: int
    patch: int
    pre: tuple[str, ...] = ()

    @property
    def release(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    @property
    def key(self) -> tuple:
        if not self.pre:
            return (*self.release, (1,))
        ids = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in self.pre)
        return (*self.release, (0, *ids))


def _split_pre(pre: str | None) -> tuple[str, ...]:
    return tuple(pre.split(".")) if pre else ()


def _coerce(text: str) -> _Semver | None:
    """Parse a candidate version, padding missing parts with zeros."""
    m = _FULL_RE.match(text.strip())
    if not m:
        return None
    major, minor, patch, pre = m.groups()
    return _Semver(int(major), int(minor or 0), int(patch or 0), _split_pre(pre))


_LOWEST_PRE = ("0",)


def _upper(major: int, minor: int, patch: int) -> tuple[str, _Semver]:
    """Exclusive upper bound below every prerelease of the given release."""
    return ("<", _Semver(major, minor, patch, _LOWEST_PRE))


_NOTHING: list[tuple[str, _Semver]] = [_upper(0, 0, 0)]


def _parse_partial(text: str) -> tuple[int | None, int | None, int | None, tuple]:
    m = _PARTIAL_RE.match(text)
    if not m:
        raise InvalidVersionRange(f"not a version: {text!r}")
    parts = m.group(1, 2, 3)
    values: list[int | None] = []
    wild = False
    for part in parts:
        if part is None or part in ("x", "X", "*"):
            wild = True
            values.append(None)
        elif wild:
            raise InvalidVersionRange(f"wildcard before a number in {text!r}")
        else:
            values.append(int(part))
    pre = _split_pre(m.group(4))
    if pre and None in values:
        raise InvalidVersionRange(f"prerelease on a partial version: {text!r}")
    return values[0], values[1], values[2], pre


def _primitive(op: str, operand: str) -> list[tuple[str, _Semver]]:
    """Desugar ``op`` + (possibly partial) operand into plain comparators."""
    major, minor, patch, pre = _parse_partial(operand)
    if major is not None and minor is not None and patch is not None:
        sv = _Semver(major, minor, patch, pre)
        return [(op or "=", sv)]
    if op in ("", "="):
        return _xrange(major, minor)
    if major is None:
        return [] if op in (">=", "<=") else list(_NOTHING)
    if op == ">":
        if minor is None:
            return [(">=", _Semver(major + 1, 0, 0))]
        return [(">=", _Semver(major, minor + 1, 0))]
    if op == ">=":
        return [(">=", _Semver(major, minor or 0, 0))]
    if op == "<":
        return [_upper(major, minor or 0, 0)]
    # op == "<="
    if minor is None:
        return [_upper(major + 1, 0, 0)]
    return [_upper(major, minor + 1, 0)]


def _xrange(major: int | None, minor: int | None) -> list[tuple[str, _Semver]]:
    if major is None:
        return []
    if minor is None:
        return [(">=", _Semver(major, 0, 0)), _upper(major + 1, 0, 0)]
    return [(">=", _Semver(major, minor, 0)), _upper(major, minor + 1, 0)]


def _caret(operand: str) -> list[tuple[str, _Semver]]:
    major, minor, patch, pre = _parse_partial(operand)
    if major is None:
        return []
    low = _Semver(major, minor or 0, patch or 0, pre)
    if minor is None:
        upper = _upper(major + 1, 0, 0)
    elif major > 0:
        upper = _upper(major + 1, 0, 0)
    elif patch is None or minor > 0:
        upper = _upper(0, minor + 1, 0)
    else:
        upper = _upper(0, 0, patch + 1)
    return [(">=", low), upper]


def _tilde(operand: str) -> list[tuple[str, _Semver]]:
    major, minor, patch, pre = _parse_partial(operand)
    if major is None:
        return []
    low = _Semver(major, minor or 0, patch or 0, pre)
    if minor is None:
        return [(">=", low), _upper(major + 1, 0, 0)]
    return [(">=", low), _upper(major, minor + 1, 0)]


def _hyphen(low: str, high: str) -> list[tuple[str, _Semver]]:
    lmaj, lmin, lpat, lpre = _parse_partial(low)
    out: list[tuple[str, _Semver]] = []
    if lmaj is not None:
        out.append((">=", _Semver(lmaj, lmin or 0, lpat or 0, lpre)))
    hmaj, hmin, hpat, hpre = _parse_partial(high)
    if hmaj is None:
        return out
    if hmin is None:
        out.append(_upper(hmaj + 1, 0, 0))
    elif hpat is None:
        out.append(_upper(hmaj, hmin + 1, 0))
    else:
        out.append(("<=", _Semver(hmaj, hmin, hpat, hpre)))
    return out


def _cmp_ok(op: str, version: _Semver, bound: _Semver) -> bool:
    a, b = version.key, bound.key
    if op == "=":
        return a == b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    if op == "<":
        return a < b
    return a <= b


def _set_ok(
    version: _Semver,
    comparators: list[tuple[str, _Semver]],
    *,
    same_tuple_prereleases: bool,
) -> bool:
    if not all(_cmp_ok(op, version, bound) for op, bound in comparators):
        return False
    if not version.pre or not same_tuple_prereleases:
        return True
    return any(
        bound.pre and bound.release == version.release for _op, bound in comparators
    )


_OP_SPACE_RE = re.compile(r"(~>|[<>]=?|=|\^|~)\s+")
_NPM_TOKEN_RE = re.compile(r"^(~>|~|\^|[<>]=?|=)?(.*)$")
_HYPHEN_RE = re.compile(r"^(\S+)\s+-\s+(\S+)$")


def _npm_sets(spec: str) -> list[list[tuple[str, _Semver]]]:
    sets: list[list[tuple[str, _Semver]]] = []
    for part in spec.split("||"):
        part = part.strip()
        hyphen = _HYPHEN_RE.match(part)
        if hyphen:
            sets.append(_hyphen(hyphen.group(1), hyphen.group(2)))
            continue
        comparators: list[tuple[str, _Semver]] = []
        for token in _OP_SPACE_RE.sub(r"\1", part).split():
            m = _NPM_TOKEN_RE.match(token)
            op, operand = (m.group(1) or "", m.group(2)) if m else ("", token)
            if not operand:
                raise InvalidVersionRange(f"operator without a version: {token!r}")
            if op in ("~", "~>"):
                comparators.extend(_tilde(operand))
            elif op == "^":
                comparators.extend(_caret(operand))
            else:
                comparators.extend(_primitive(op, operand))
        sets.append(comparators)
    return sets


_CARGO_TOKEN_RE = re.compile(r"^(>=|<=|>|<|=|~|\^)?\s*(.*)$")


def _cargo_sets(spec: str) -> list[list[tuple[str, _Semver]]]:
    if "||" in spec:
        raise InvalidVersionRange("Cargo requirements do not support '||'")
    comparators: list[tuple[str, _Semver]] = []
    for token in spec.split(","):
        token = token.strip()
        m = _CARGO_TOKEN_RE.match(token)
        op, operand = (m.group(1) or "", m.group(2).strip()) if m else ("", token)
        if not operand or any(ch.isspace() for ch in operand):
            raise InvalidVersionRange(f"bad Cargo comparator: {token!r}")
        # Only the core version can hold a wildcard; prerelease and build
        # identifiers such as "next" or "x86" are plain text.
        core = re.split(r"[-+]", operand, maxsplit=1)[0]
        wildcard = any(ch in "xX*" for ch in core)
        if op == "^" or (op == "" and not wildcard):
            comparators.extend(_caret(operand))
        elif op == "~":
            comparators.extend(_tilde(operand))
        else:
            comparators.extend(_primitive(op, operand))
    return [comparators]


_GO_TOKEN_RE = re.compile(r"^([<>]=?|=)?(.*)$")


def _go_sets(spec: str) -> list[list[tuple[str, _Semver]]]:
    sets: list[list[tuple[str, _Semver]]] = []
    for part in spec.split("||"):
        part = _OP_SPACE_RE.sub(r"\1", part.strip())
        comparators: list[tuple[str, _Semver]] = []
        for token in re.split(r"[\s,]+", part):
            if not token:
                continue
            if token[0] in "^~":
                raise InvalidVersionRange(f"Go version queries have no {token[0]!r}")
            m = _GO_TOKEN_RE.match(token)
            op, operand = (m.group(1) or "", m.group(2)) if m else ("", token)
            if not operand:
                raise InvalidVersionRange(f"operator without a version: {token!r}")
            if op:
                comparators.extend(_primitive(op, operand))
                continue
            major, minor, patch, pre = _parse_partial(operand)
            if major is not None and minor is not None and patch is not None:
                # A full version in go.mod is a minimum within its major.
                comparators.append((">=", _Semver(major, minor, patch, pre)))
                comparators.append(_upper(major + 1, 0, 0))
            else:
                comparators.extend(_xrange(major, minor))
        sets.append(comparators)
    return sets


def _semver_pick(spec: str, parsed: list[tuple[_Semver, str]], ecosystem: str):
    if ecosystem == "cargo":
        sets = _cargo_sets(spec)
    elif ecosystem == "go":
        sets = _go_sets(spec)
    else:
        sets = _npm_sets(spec)
    same_tuple = ecosystem != "go"
    hits = [
        (sv, raw)
        for sv, raw in parsed
        if any(_set_ok(sv, s, same_tuple_prereleases=same_tuple) for s in sets)
    ]
    if ecosystem == "go":
        stable = [hit for hit in hits if not hit[0].pre]
        hits = stable or hits
    if not hits:
        return None
    return max(hits, key=lambda hit: hit[0].key)[1]


def _semver_parsed(candidates: list[str]) -> list[tuple[_Semver, str]]:
    out = []
    for raw in candidates:
        sv = _coerce(raw)
        if sv is not None:
            out.append((sv, raw))
    return out


def _semver_any(candidates: list[str]) -> str:
    parsed = _semver_parsed(candidates)
    stable = [hit for hit in parsed if not hit[0].pre]
    pool = stable or parsed
    if not pool:
        return candidates[0]
    return max(pool, key=lambda hit: hit[0].key)[1]


def _semver_bare_equal(spec: str, candidates: list[str]) -> str | None:
    if not _BARE_FULL_RE.match(spec):
        return None
    target = _coerce(spec)
    for raw in candidates:
        sv = _coerce(raw)
        if sv is not None and target is not None and sv.key == target.key:
            return raw
    return None


# ---------------------------------------------------------------------------
# PyPI: PEP 440 via packaging, Poetry constraints translated to PEP 440
# ---------------------------------------------------------------------------

_PEP440_OP_RE = re.compile(r"^(===|==|!=|~=|<=|>=|<|>)\s*(.+)$")


def _bump(release: tuple[int, ...], index: int) -> str:
    bumped = [*release[:index], release[index] + 1]
    bumped += [0] * (len(release) - len(bumped))
    return ".".join(str(part) for part in bumped)


def _poetry_release(text: str, op: str) -> tuple[str, tuple[int, ...]]:
    from packaging.version import InvalidVersion, Version

    text = text.strip()
    if not text:
        raise InvalidVersionRange(f"{op!r} without a version")
    try:
        return text, Version(text).release
    except InvalidVersion as exc:
        raise InvalidVersionRange(f"not a PEP 440 version: {text!r}") from exc


def _poetry_to_pep440(constraint: str) -> list[str]:
    """Translate one Poetry/PEP 440 constraint into PEP 440 specifiers."""
    c = constraint.strip()
    if c in ("", "*"):
        return []
    if c.startswith("^"):
        base, release = _poetry_release(c[1:], "^")
        nonzero = next((i for i, part in enumerate(release) if part), None)
        index = nonzero if nonzero is not None else len(release) - 1
        return [f">={base}", f"<{_bump(release, index)}"]
    if c.startswith("~") and not c.startswith("~="):
        base, release = _poetry_release(c[1:], "~")
        index = 0 if len(release) == 1 else 1
        return [f">={base}", f"<{_bump(release, index)}"]
    m = _PEP440_OP_RE.match(c)
    if m:
        return [f"{m.group(1)}{m.group(2).strip()}"]
    if c.startswith("="):
        return [f"=={c[1:].strip()}"]
    return [f"=={c}"]


def _pypi_sets(spec: str) -> list[Any]:
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    s = spec.split(";", 1)[0].strip()
    if "@" in s:
        raise InvalidVersionRange("direct URL references have no version range")
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    sets = []
    for part in re.split(r"\s*\|\|?\s*", s):
        specifiers: list[str] = []
        for chunk in part.split(","):
            joined = re.sub(r"(===|==|!=|~=|<=|>=|<|>|\^|~|=)\s+", r"\1", chunk)
            for constraint in joined.split():
                specifiers.extend(_poetry_to_pep440(constraint))
        try:
            sets.append(SpecifierSet(",".join(specifiers)))
        except InvalidSpecifier as exc:
            raise InvalidVersionRange(f"invalid PEP 440 specifier: {exc}") from exc
    return sets


def _pypi_parsed(candidates: list[str]) -> list[tuple[Any, str]]:
    from packaging.version import InvalidVersion, Version

    out = []
    for raw in candidates:
        try:
            out.append((Version(raw), raw))
        except InvalidVersion:
            continue
    return out


def _pypi_pick(spec: str, candidates: list[str]) -> str | None:
    sets = _pypi_sets(spec)
    parsed = _pypi_parsed(candidates)
    stable: list[tuple[Any, str]] = []
    explicit_pre: list[tuple[Any, str]] = []
    fallback_pre: list[tuple[Any, str]] = []
    for spec_set in sets:
        hits = [hit for hit in parsed if spec_set.contains(hit[0], prereleases=True)]
        finals = [hit for hit in hits if not hit[0].is_prerelease]
        pres = [hit for hit in hits if hit[0].is_prerelease]
        stable.extend(finals)
        if spec_set.prereleases:
            explicit_pre.extend(pres)
        elif not finals:
            fallback_pre.extend(pres)
    pool = stable + explicit_pre if stable else explicit_pre + fallback_pre
    if not pool:
        return None
    return max(pool, key=lambda hit: hit[0])[1]


def _pypi_any(candidates: list[str]) -> str:
    parsed = _pypi_parsed(candidates)
    stable = [hit for hit in parsed if not hit[0].is_prerelease]
    pool = stable or parsed
    if not pool:
        return candidates[0]
    return max(pool, key=lambda hit: hit[0])[1]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _available_detail(candidates: list[str], ecosystem: str) -> str:
    if ecosystem == "pypi":
        ordered = [raw for _v, raw in sorted(_pypi_parsed(candidates), reverse=True)]
    else:
        parsed = _semver_parsed(candidates)
        ordered = [
            raw for _v, raw in sorted(parsed, key=lambda h: h[0].key, reverse=True)
        ]
    ordered += [raw for raw in candidates if raw not in ordered]
    shown = ", ".join(ordered[:_DETAIL_VERSIONS])
    extra = len(ordered) - _DETAIL_VERSIONS
    if extra > 0:
        shown += f" (and {extra} more)"
    return f"available: {shown}"


def resolve_version(
    spec: str | None,
    candidates: Iterable[str],
    ecosystem: str | None = None,
) -> VersionResolution:
    """Resolve ``spec`` to the highest satisfying entry of ``candidates``.

    ``ecosystem`` accepts any alias known to :func:`normalize_ecosystem`;
    unknown or missing values fall back to :func:`infer_ecosystem`.
    """
    raw_spec = (spec or "").strip()
    pool = [c for c in dict.fromkeys(str(c) for c in candidates) if c]
    eco = normalize_ecosystem(ecosystem) or infer_ecosystem(raw_spec)

    if len(raw_spec) > MAX_SPEC_LENGTH:
        return VersionResolution(
            raw_spec[:MAX_SPEC_LENGTH],
            eco,
            None,
            "invalid_range",
            f"version spec longer than {MAX_SPEC_LENGTH} characters",
        )
    if not pool:
        return VersionResolution(
            raw_spec, eco, None, "no_candidates", "no indexed versions to match"
        )
    if raw_spec in pool:
        return VersionResolution(raw_spec, eco, raw_spec, "exact")
    if raw_spec in _ANY_SPECS:
        chosen = _pypi_any(pool) if eco == "pypi" else _semver_any(pool)
        return VersionResolution(raw_spec, eco, chosen, "any")

    try:
        if eco == "pypi":
            chosen = _pypi_pick(raw_spec, pool)
        else:
            equal = _semver_bare_equal(raw_spec, pool)
            if equal is not None:
                return VersionResolution(raw_spec, eco, equal, "exact")
            if _BARE_LONG_RE.match(raw_spec):
                chosen = None
            else:
                chosen = _semver_pick(raw_spec, _semver_parsed(pool), eco)
    except InvalidVersionRange as exc:
        return VersionResolution(raw_spec, eco, None, "invalid_range", str(exc))

    if chosen is None:
        return VersionResolution(
            raw_spec, eco, None, "no_match", _available_detail(pool, eco)
        )
    return VersionResolution(raw_spec, eco, chosen, "range")
