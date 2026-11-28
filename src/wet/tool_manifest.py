"""MCP tool manifest and its optional Sigstore bundle verification.

The *tool manifest* is the canonical JSON description of the tool surface this
server advertises to MCP clients::

    {"manifest_version": 1, "server": "wet", "version": "<package version>",
     "tools": [{"name", "title", "description", "inputSchema",
                "outputSchema", "annotations", "execution"}, ...]}

Tools are sorted by name and only the protocol-visible fields above are kept
(internal ``_meta`` is dropped). The bytes are ``json.dumps`` with sorted keys,
compact separators and UTF-8 output, with no trailing newline, so the same
tool surface always serializes to the same bytes. ``wet manifest show`` prints
exactly those bytes; sign them with any Sigstore client to get a bundle.

On startup ``TOOL_MANIFEST_VERIFY`` selects what happens with that bundle:

- ``off`` (default): nothing is checked.
- ``warn``: the bundle is verified and any failure is logged; the server
  still starts.
- ``strict``: a missing or invalid bundle, a bad signature, an unexpected
  signer identity, or an offline host without a cached trust root stops the
  server from starting.

A changed tool description or schema changes the manifest bytes, so a bundle
signed for one tool surface does not verify another. That is the point: a
reviewed tool surface stays pinned until it is reviewed and signed again.

The ``sigstore`` package is an optional extra (``n24q02m-wet[sigstore]``).
Verification itself is free and keyless; only the trust root refresh needs the
network, and ``TOOL_MANIFEST_TRUSTED_ROOT`` points at a cached
``trusted_root.json`` so offline hosts can still verify.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from loguru import logger

MANIFEST_VERSION = 1
VERIFY_MODES = ("off", "warn", "strict")
MAX_BUNDLE_BYTES = 1024 * 1024
BUNDLE_FILE_NAME = "tool-manifest.sigstore.json"
_TOOL_FIELDS = (
    "name",
    "title",
    "description",
    "inputSchema",
    "outputSchema",
    "annotations",
    "execution",
)
_MAX_DETAIL_CHARS = 300

STATUS_DISABLED = "disabled"
STATUS_VERIFIED = "verified"
STATUS_VERIFIED_CACHED = "verified (cached trust root)"
STATUS_OFFLINE = "unverified (offline)"
STATUS_MISSING_BUNDLE = "unverified (missing bundle)"
STATUS_NO_IDENTITY = "unverified (no identity configured)"
STATUS_NO_SIGSTORE = "unverified (sigstore not installed)"
STATUS_INVALID_BUNDLE = "invalid bundle"
STATUS_INVALID_SIGNATURE = "invalid signature"
STATUS_IDENTITY_MISMATCH = "identity mismatch"
STATUS_INVALID_TRUST_ROOT = "invalid trust root"
# The check itself broke (an unexpected exception while building the manifest
# or verifying it): warn mode reports it and starts, strict mode refuses.
STATUS_ERROR = "error"
_VERIFIED = (STATUS_VERIFIED, STATUS_VERIFIED_CACHED)


class ManifestVerificationError(RuntimeError):
    """Strict mode refused the tool manifest (or the mode is misconfigured)."""


class BundleCheckError(Exception):
    """Base class for the outcomes a bundle verifier can report."""


class InvalidBundleError(BundleCheckError):
    """The bundle is not a Sigstore bundle."""


class InvalidSignatureError(BundleCheckError):
    """The signature does not cover these manifest bytes."""


class IdentityMismatchError(BundleCheckError):
    """The bundle was signed by an unexpected identity or issuer."""


class TrustRootOfflineError(BundleCheckError):
    """The trust root could not be refreshed and none is cached."""


class TrustRootError(BundleCheckError):
    """The configured cached trust root cannot be loaded."""


class SigstoreMissingError(BundleCheckError):
    """The optional ``sigstore`` package is not installed."""


_ERROR_STATUS: tuple[tuple[type[BundleCheckError], str], ...] = (
    (InvalidBundleError, STATUS_INVALID_BUNDLE),
    (InvalidSignatureError, STATUS_INVALID_SIGNATURE),
    (IdentityMismatchError, STATUS_IDENTITY_MISMATCH),
    (TrustRootOfflineError, STATUS_OFFLINE),
    (TrustRootError, STATUS_INVALID_TRUST_ROOT),
    (SigstoreMissingError, STATUS_NO_SIGSTORE),
)

_HINTS = {
    STATUS_OFFLINE: (
        "the Sigstore trust root could not be refreshed; set "
        "TOOL_MANIFEST_TRUSTED_ROOT to a cached trusted_root.json to verify offline"
    ),
    STATUS_MISSING_BUNDLE: (
        "sign the output of `wet manifest show` and point TOOL_MANIFEST_BUNDLE "
        "at the bundle"
    ),
    STATUS_INVALID_SIGNATURE: (
        "the tool surface changed since the bundle was signed; review it with "
        "`wet manifest show` and sign it again"
    ),
    STATUS_NO_SIGSTORE: "install the extra: pip install 'n24q02m-wet[sigstore]'",
}


class BundleVerifier(Protocol):
    """Verifies a Sigstore bundle over ``artifact`` for one signer identity."""

    @property
    def cached(self) -> bool:
        """Whether verification uses a cached trust root (no network)."""
        ...  # pragma: no cover

    def verify(
        self, artifact: bytes, bundle: bytes, *, identity: str, issuer: str
    ) -> None:
        """Return on success; raise a :class:`BundleCheckError` otherwise."""
        ...  # pragma: no cover


@dataclass(frozen=True)
class ManifestCheck:
    """The outcome of one manifest check."""

    mode: str
    status: str
    digest: str = ""
    bundle: str = ""
    identity: str = ""
    issuer: str = ""
    detail: str = ""

    @property
    def verified(self) -> bool:
        return self.status in _VERIFIED

    def with_mode(self, mode: str) -> ManifestCheck:
        return replace(self, mode=mode)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "verified": self.verified,
            "digest": self.digest,
            "bundle": self.bundle,
            "identity": self.identity,
            "issuer": self.issuer,
            "detail": self.detail,
        }


# -- the manifest -------------------------------------------------------------


async def build_manifest(server: Any) -> dict[str, Any]:
    """Return the canonical manifest of every tool ``server`` exposes."""
    tools = []
    for tool in await server.list_tools():
        rendered = tool.to_mcp_tool().model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        tools.append({key: rendered[key] for key in _TOOL_FIELDS if key in rendered})
    tools.sort(key=lambda item: item["name"])
    return {
        "manifest_version": MANIFEST_VERSION,
        "server": server.name,
        "version": server.version,
        "tools": tools,
    }


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Serialize ``manifest`` to its canonical bytes (the signed artifact)."""
    return json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def manifest_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def default_bundle_path() -> Path:
    from wet.config import settings

    return settings.get_data_dir() / BUNDLE_FILE_NAME


# -- Sigstore adapter ---------------------------------------------------------


class SigstoreVerifier:
    """:class:`BundleVerifier` backed by the ``sigstore`` package.

    With ``trusted_root`` set, that cached ``trusted_root.json`` is used and
    no network is touched. Otherwise the production trust root is refreshed
    over TUF; when that fails (offline host) :class:`TrustRootOfflineError`
    is raised instead of crashing.
    """

    def __init__(self, trusted_root: str | Path | None = None) -> None:
        self.trusted_root = Path(trusted_root) if trusted_root else None

    @property
    def cached(self) -> bool:
        return self.trusted_root is not None

    def verify(
        self, artifact: bytes, bundle: bytes, *, identity: str, issuer: str
    ) -> None:
        try:
            from sigstore.errors import Error as SigstoreError
            from sigstore.errors import VerificationError
            from sigstore.models import Bundle, TrustedRoot
            from sigstore.verify import Verifier, policy
        except ImportError as exc:
            raise SigstoreMissingError(
                "the sigstore package is not installed; "
                "pip install 'n24q02m-wet[sigstore]'"
            ) from exc

        try:
            parsed = Bundle.from_json(bundle)
        except Exception as exc:
            raise InvalidBundleError(_short(exc)) from exc

        if self.trusted_root is not None:
            try:
                verifier = Verifier(
                    trusted_root=TrustedRoot.from_file(str(self.trusted_root))
                )
            except (OSError, ValueError, SigstoreError) as exc:
                raise TrustRootError(
                    f"cannot load the cached trust root: {_short(exc)}"
                ) from exc
        else:
            try:
                verifier = Verifier.production(offline=False)
            except (OSError, SigstoreError) as exc:
                raise TrustRootOfflineError(
                    f"trust root refresh failed: {_short(exc)}"
                ) from exc

        expected = policy.Identity(identity=identity, issuer=issuer)
        try:
            verifier.verify_artifact(artifact, parsed, expected)
        except VerificationError as exc:
            try:
                expected.verify(parsed.signing_certificate)
            except VerificationError:
                raise IdentityMismatchError(
                    f"bundle is not signed by {identity} via {issuer}"
                ) from exc
            raise InvalidSignatureError(_short(exc)) from exc


def _short(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text[:_MAX_DETAIL_CHARS]


# -- checking -----------------------------------------------------------------


def verify_manifest(
    data: bytes,
    *,
    mode: str,
    bundle_path: str | Path,
    identity: str,
    issuer: str,
    verifier: BundleVerifier,
) -> ManifestCheck:
    """Check ``data`` against the bundle at ``bundle_path``; never raises
    for a verification failure (see :func:`enforce`)."""
    if mode not in VERIFY_MODES:
        raise ManifestVerificationError(
            f"TOOL_MANIFEST_VERIFY must be off, warn or strict (got {mode[:20]!r})"
        )
    identity = identity.strip()
    issuer = issuer.strip()
    base = ManifestCheck(
        mode=mode,
        status=STATUS_DISABLED,
        digest=manifest_digest(data),
        bundle=str(bundle_path),
        identity=identity,
        issuer=issuer,
    )
    if mode == "off":
        return base

    path = Path(bundle_path)
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BUNDLE_BYTES + 1)
    except OSError:
        return _failed(base, STATUS_MISSING_BUNDLE, f"no readable bundle at {path}")
    if len(raw) > MAX_BUNDLE_BYTES:
        return _failed(
            base, STATUS_INVALID_BUNDLE, f"bundle exceeds {MAX_BUNDLE_BYTES} bytes"
        )
    if not identity or not issuer:
        return _failed(
            base,
            STATUS_NO_IDENTITY,
            "set TOOL_MANIFEST_IDENTITY and TOOL_MANIFEST_ISSUER to the expected "
            "signer",
        )

    try:
        verifier.verify(data, raw, identity=identity, issuer=issuer)
    except BundleCheckError as exc:
        status = next(s for cls, s in _ERROR_STATUS if isinstance(exc, cls))
        return _failed(base, status, _short(exc))
    status = STATUS_VERIFIED_CACHED if verifier.cached else STATUS_VERIFIED
    return replace(base, status=status)


def _failed(base: ManifestCheck, status: str, detail: str) -> ManifestCheck:
    return replace(base, status=status, detail=detail)


def enforce(check: ManifestCheck) -> ManifestCheck:
    """Log the outcome; in strict mode raise unless the manifest verified."""
    if check.mode == "off" or check.verified:
        if check.verified:
            logger.info(f"Tool manifest {check.status} ({check.digest})")
        return check
    hint = _HINTS.get(check.status, "")
    message = f"tool manifest {check.status}: {check.detail}"
    if hint:
        message += f" ({hint})"
    if check.mode == "strict":
        logger.error(message)
        raise ManifestVerificationError(message)
    logger.warning(message)
    return check


async def check_tool_manifest(
    server: Any, *, verifier: BundleVerifier | None = None
) -> ManifestCheck:
    """Run the startup check configured by the ``TOOL_MANIFEST_*`` settings.

    An unexpected exception while building or verifying the manifest becomes
    status ``error``: warn mode logs it and lets the server start, strict
    mode raises :class:`ManifestVerificationError`. A bad mode value always
    raises.
    """
    from wet.config import settings

    mode = settings.tool_manifest_verify.strip().lower()
    if mode == "off":
        return ManifestCheck(mode=mode, status=STATUS_DISABLED)
    bundle = settings.tool_manifest_bundle.strip() or str(default_bundle_path())
    trusted_root = settings.tool_manifest_trusted_root.strip() or None
    try:
        data = manifest_bytes(await build_manifest(server))
        check = await asyncio.to_thread(
            verify_manifest,
            data,
            mode=mode,
            bundle_path=bundle,
            identity=settings.tool_manifest_identity,
            issuer=settings.tool_manifest_issuer,
            verifier=verifier or SigstoreVerifier(trusted_root=trusted_root),
        )
    except ManifestVerificationError:
        raise
    except Exception as exc:
        check = ManifestCheck(
            mode=mode,
            status=STATUS_ERROR,
            bundle=bundle,
            identity=settings.tool_manifest_identity.strip(),
            issuer=settings.tool_manifest_issuer.strip(),
            detail=f"{type(exc).__name__}: {_short(exc)}",
        )
    return enforce(check)
