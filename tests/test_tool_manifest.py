"""Canonical MCP tool manifest and its Sigstore bundle verification.

Every test is offline: the Sigstore client is replaced by either a protocol
fake (``_FakeVerifier``) or a fake ``sigstore`` package installed into
``sys.modules`` that mimics the small API surface the adapter uses.
"""

from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

from wet import tool_manifest as tm
from wet.tool_manifest import (
    STATUS_DISABLED,
    STATUS_IDENTITY_MISMATCH,
    STATUS_INVALID_BUNDLE,
    STATUS_INVALID_SIGNATURE,
    STATUS_INVALID_TRUST_ROOT,
    STATUS_MISSING_BUNDLE,
    STATUS_NO_IDENTITY,
    STATUS_NO_SIGSTORE,
    STATUS_OFFLINE,
    STATUS_VERIFIED,
    STATUS_VERIFIED_CACHED,
    IdentityMismatchError,
    InvalidBundleError,
    InvalidSignatureError,
    ManifestVerificationError,
    SigstoreMissingError,
    SigstoreVerifier,
    TrustRootError,
    TrustRootOfflineError,
    build_manifest,
    check_tool_manifest,
    manifest_bytes,
    manifest_digest,
    verify_manifest,
)

IDENTITY = "release@example.invalid"
ISSUER = "https://issuer.example.invalid"
ARTIFACT = b'{"manifest_version":1,"server":"wet","tools":[]}'


# ---------------------------------------------------------------------------
# The manifest itself
# ---------------------------------------------------------------------------


async def test_manifest_lists_every_tool_canonically() -> None:
    from wet import server as srv

    manifest = await build_manifest(srv.mcp)
    assert manifest["manifest_version"] == 1
    assert manifest["server"] == "wet"
    assert manifest["version"] == srv._server_version
    names = [tool["name"] for tool in manifest["tools"]]
    assert names == [
        "config",
        "docs_import_source",
        "extract",
        "help",
        "media",
        "search",
    ]
    search = next(tool for tool in manifest["tools"] if tool["name"] == "search")
    assert set(search) <= {
        "name",
        "title",
        "description",
        "inputSchema",
        "outputSchema",
        "annotations",
        "execution",
    }
    assert "docs_query" in search["description"]
    assert "docs_import_source" not in search["description"]
    importer = next(t for t in manifest["tools"] if t["name"] == "docs_import_source")
    assert importer["annotations"]["destructiveHint"] is True
    assert search["inputSchema"]["properties"]["action"]

    data = manifest_bytes(manifest)
    assert data == manifest_bytes(await build_manifest(srv.mcp))
    assert json.loads(data) == manifest
    compact = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert data == compact.encode("utf-8")
    assert not data.endswith(b"\n")


def test_manifest_bytes_and_digest_are_stable() -> None:
    first = {"tools": [{"name": "a", "description": "x"}], "server": "wet"}
    reordered = {"server": "wet", "tools": [{"description": "x", "name": "a"}]}
    assert manifest_bytes(first) == manifest_bytes(reordered)
    digest = manifest_digest(manifest_bytes(first))
    assert digest == "sha256:" + hashlib.sha256(manifest_bytes(first)).hexdigest()
    changed = {"server": "wet", "tools": [{"description": "y", "name": "a"}]}
    assert manifest_digest(manifest_bytes(changed)) != digest
    assert manifest_bytes({"text": "café"}) == '{"text":"café"}'.encode()


# ---------------------------------------------------------------------------
# verify_manifest with a protocol fake
# ---------------------------------------------------------------------------


class _FakeVerifier:
    def __init__(self, error: Exception | None = None, *, cached: bool = False):
        self.error = error
        self.cached = cached
        self.calls: list[tuple[bytes, bytes, str, str]] = []

    def verify(
        self, artifact: bytes, bundle: bytes, *, identity: str, issuer: str
    ) -> None:
        self.calls.append((artifact, bundle, identity, issuer))
        if self.error is not None:
            raise self.error


def _bundle(tmp_path: Path, content: bytes = b'{"bundle": true}') -> Path:
    path = tmp_path / "tool-manifest.sigstore.json"
    path.write_bytes(content)
    return path


def _verify(tmp_path: Path, verifier, **overrides):
    kwargs = {
        "mode": "strict",
        "bundle_path": _bundle(tmp_path),
        "identity": IDENTITY,
        "issuer": ISSUER,
        "verifier": verifier,
    }
    kwargs.update(overrides)
    return verify_manifest(ARTIFACT, **kwargs)


def test_off_mode_does_nothing(tmp_path: Path) -> None:
    fake = _FakeVerifier()
    check = _verify(tmp_path, fake, mode="off")
    assert check.status == STATUS_DISABLED
    assert check.verified is False
    assert fake.calls == []


def test_unknown_mode_fails_clearly(tmp_path: Path) -> None:
    with pytest.raises(ManifestVerificationError, match="off, warn or strict"):
        _verify(tmp_path, _FakeVerifier(), mode="stric")


def test_verified_with_identity(tmp_path: Path) -> None:
    fake = _FakeVerifier()
    check = _verify(tmp_path, fake)
    assert check.status == STATUS_VERIFIED
    assert check.verified is True
    assert check.digest == manifest_digest(ARTIFACT)
    assert fake.calls == [(ARTIFACT, b'{"bundle": true}', IDENTITY, ISSUER)]
    data = check.as_dict()
    assert data["status"] == STATUS_VERIFIED
    assert data["identity"] == IDENTITY
    assert data["issuer"] == ISSUER
    assert data["verified"] is True


def test_verified_with_cached_trust_root(tmp_path: Path) -> None:
    check = _verify(tmp_path, _FakeVerifier(cached=True))
    assert check.status == STATUS_VERIFIED_CACHED
    assert check.verified is True


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (InvalidBundleError("not a bundle"), STATUS_INVALID_BUNDLE),
        (InvalidSignatureError("digest differs"), STATUS_INVALID_SIGNATURE),
        (IdentityMismatchError("other signer"), STATUS_IDENTITY_MISMATCH),
        (TrustRootOfflineError("no network"), STATUS_OFFLINE),
        (TrustRootError("unreadable"), STATUS_INVALID_TRUST_ROOT),
        (SigstoreMissingError("not installed"), STATUS_NO_SIGSTORE),
    ],
)
def test_failures_map_to_statuses(tmp_path: Path, error, status) -> None:
    check = _verify(tmp_path, _FakeVerifier(error), mode="warn")
    assert check.status == status
    assert check.verified is False
    assert str(error) in check.detail


def test_missing_bundle_identity_and_oversized_bundle(tmp_path: Path) -> None:
    fake = _FakeVerifier()
    missing = _verify(tmp_path, fake, bundle_path=tmp_path / "absent.json")
    assert missing.status == STATUS_MISSING_BUNDLE
    assert "absent.json" in missing.detail
    no_identity = _verify(tmp_path, fake, identity="")
    assert no_identity.status == STATUS_NO_IDENTITY
    assert "TOOL_MANIFEST_IDENTITY" in no_identity.detail
    no_issuer = _verify(tmp_path, fake, issuer="  ")
    assert no_issuer.status == STATUS_NO_IDENTITY
    big = tmp_path / "big.sigstore.json"
    big.write_bytes(b"x" * (tm.MAX_BUNDLE_BYTES + 1))
    oversized = _verify(tmp_path, fake, bundle_path=big)
    assert oversized.status == STATUS_INVALID_BUNDLE
    assert fake.calls == []
    unreadable = _verify(tmp_path, fake, bundle_path=tmp_path)
    assert unreadable.status == STATUS_MISSING_BUNDLE


def test_enforce_warn_logs_and_strict_raises(tmp_path: Path) -> None:
    offline = _verify(tmp_path, _FakeVerifier(TrustRootOfflineError("down")))
    assert tm.enforce(offline.with_mode("warn")) is not None
    with pytest.raises(ManifestVerificationError) as exc:
        tm.enforce(offline)
    message = str(exc.value)
    assert STATUS_OFFLINE in message
    assert "TOOL_MANIFEST_TRUSTED_ROOT" in message
    ok = _verify(tmp_path, _FakeVerifier())
    assert tm.enforce(ok) is ok
    disabled = _verify(tmp_path, _FakeVerifier(), mode="off")
    assert tm.enforce(disabled) is disabled
    mismatch = _verify(tmp_path, _FakeVerifier(IdentityMismatchError("other")))
    assert tm.enforce(mismatch.with_mode("warn")).status == STATUS_IDENTITY_MISMATCH
    with pytest.raises(ManifestVerificationError, match="identity mismatch: other$"):
        tm.enforce(mismatch)


# ---------------------------------------------------------------------------
# SigstoreVerifier against a fake sigstore package
# ---------------------------------------------------------------------------


class _Controls:
    def __init__(self) -> None:
        self.offline = False
        self.production_calls: list[bool] = []
        self.roots: list[str] = []


def _fake_bundle(artifact: bytes, san: str = IDENTITY, issuer: str = ISSUER) -> bytes:
    return json.dumps(
        {
            "sha256": hashlib.sha256(artifact).hexdigest(),
            "san": san,
            "issuer": issuer,
        }
    ).encode()


@pytest.fixture
def fake_sigstore(monkeypatch) -> _Controls:
    controls = _Controls()

    errors = types.ModuleType("sigstore.errors")

    class Error(Exception):
        pass

    class VerificationError(Error):
        pass

    errors.Error = Error
    errors.VerificationError = VerificationError

    models = types.ModuleType("sigstore.models")

    class _Cert:
        def __init__(self, san: str, issuer: str) -> None:
            self.san = san
            self.issuer = issuer

    class Bundle:
        def __init__(self, data: dict) -> None:
            self.sha256 = data["sha256"]
            self.signing_certificate = _Cert(data["san"], data["issuer"])

        @classmethod
        def from_json(cls, raw: bytes) -> Bundle:
            try:
                return cls(json.loads(raw))
            except (ValueError, KeyError) as exc:
                raise Error("invalid bundle") from exc

    class TrustedRoot:
        @classmethod
        def from_file(cls, path: str) -> TrustedRoot:
            controls.roots.append(path)
            if Path(path).read_text(encoding="utf-8") != "trusted-root":
                raise Error("bad trusted root")
            return cls()

    models.Bundle = Bundle
    models.TrustedRoot = TrustedRoot

    verify = types.ModuleType("sigstore.verify")
    policy = types.ModuleType("sigstore.verify.policy")

    class Identity:
        def __init__(self, *, identity: str, issuer: str | None = None) -> None:
            self.identity = identity
            self.issuer = issuer

        def verify(self, cert: _Cert) -> None:
            if cert.issuer != self.issuer or cert.san != self.identity:
                raise VerificationError("Certificate's SANs do not match")

    policy.Identity = Identity

    class Verifier:
        def __init__(self, *, trusted_root: TrustedRoot) -> None:
            self.trusted_root = trusted_root

        @classmethod
        def production(cls, *, offline: bool = False) -> Verifier:
            controls.production_calls.append(offline)
            if controls.offline:
                raise Error("Failed to refresh TUF metadata")
            return cls(trusted_root=TrustedRoot())

        def verify_artifact(self, input_: bytes, bundle: Bundle, policy) -> None:
            if hashlib.sha256(input_).hexdigest() != bundle.sha256:
                raise VerificationError("artifact digest does not match")
            policy.verify(bundle.signing_certificate)

    verify.Verifier = Verifier
    verify.policy = policy

    package = types.ModuleType("sigstore")
    package.errors = errors
    package.models = models
    package.verify = verify
    for name, module in {
        "sigstore": package,
        "sigstore.errors": errors,
        "sigstore.models": models,
        "sigstore.verify": verify,
        "sigstore.verify.policy": policy,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    return controls


def _sigstore_check(tmp_path: Path, bundle: bytes, **kwargs):
    path = _bundle(tmp_path, bundle)
    trusted_root = kwargs.pop("trusted_root", None)
    return verify_manifest(
        ARTIFACT,
        mode=kwargs.pop("mode", "strict"),
        bundle_path=path,
        identity=kwargs.pop("identity", IDENTITY),
        issuer=kwargs.pop("issuer", ISSUER),
        verifier=SigstoreVerifier(trusted_root=trusted_root),
    )


def test_sigstore_online_verification(tmp_path: Path, fake_sigstore) -> None:
    check = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT))
    assert check.status == STATUS_VERIFIED
    assert fake_sigstore.production_calls == [False]


def test_sigstore_detects_tampering_and_identity(tmp_path: Path, fake_sigstore) -> None:
    tampered = _sigstore_check(tmp_path, _fake_bundle(b"other tool surface"))
    assert tampered.status == STATUS_INVALID_SIGNATURE
    other_signer = _sigstore_check(
        tmp_path, _fake_bundle(ARTIFACT, san="intruder@example.invalid")
    )
    assert other_signer.status == STATUS_IDENTITY_MISMATCH
    other_issuer = _sigstore_check(
        tmp_path, _fake_bundle(ARTIFACT, issuer="https://elsewhere.invalid")
    )
    assert other_issuer.status == STATUS_IDENTITY_MISMATCH
    garbage = _sigstore_check(tmp_path, b"not json at all")
    assert garbage.status == STATUS_INVALID_BUNDLE


def test_sigstore_offline_without_cached_root(tmp_path: Path, fake_sigstore) -> None:
    fake_sigstore.offline = True
    warn = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT), mode="warn")
    assert warn.status == STATUS_OFFLINE
    assert tm.enforce(warn) is warn
    strict = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT))
    with pytest.raises(ManifestVerificationError, match="offline"):
        tm.enforce(strict)


def test_sigstore_offline_with_cached_root(tmp_path: Path, fake_sigstore) -> None:
    fake_sigstore.offline = True
    root = tmp_path / "trusted_root.json"
    root.write_text("trusted-root", encoding="utf-8")
    check = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT), trusted_root=root)
    assert check.status == STATUS_VERIFIED_CACHED
    assert fake_sigstore.production_calls == []
    assert fake_sigstore.roots == [str(root)]

    root.write_text("corrupted", encoding="utf-8")
    bad = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT), trusted_root=root)
    assert bad.status == STATUS_INVALID_TRUST_ROOT
    missing = _sigstore_check(
        tmp_path, _fake_bundle(ARTIFACT), trusted_root=tmp_path / "gone.json"
    )
    assert missing.status == STATUS_INVALID_TRUST_ROOT


def test_sigstore_not_installed(tmp_path: Path, monkeypatch) -> None:
    for name in ("sigstore", "sigstore.errors", "sigstore.models", "sigstore.verify"):
        monkeypatch.setitem(sys.modules, name, None)
    check = _sigstore_check(tmp_path, _fake_bundle(ARTIFACT), mode="warn")
    assert check.status == STATUS_NO_SIGSTORE
    assert "n24q02m-wet[sigstore]" in check.detail
    assert SigstoreVerifier().cached is False


# ---------------------------------------------------------------------------
# Settings, startup and CLI
# ---------------------------------------------------------------------------


@pytest.fixture
def manifest_settings(monkeypatch, tmp_path: Path):
    from wet.config import settings

    monkeypatch.setattr(settings, "tool_manifest_verify", "off")
    monkeypatch.setattr(settings, "tool_manifest_bundle", "")
    monkeypatch.setattr(settings, "tool_manifest_identity", IDENTITY)
    monkeypatch.setattr(settings, "tool_manifest_issuer", ISSUER)
    monkeypatch.setattr(settings, "tool_manifest_trusted_root", "")
    return settings


async def test_check_off_skips_building(manifest_settings, monkeypatch) -> None:
    async def _never(server):
        raise AssertionError("manifest must not be built when the check is off")

    monkeypatch.setattr(tm, "build_manifest", _never)
    check = await check_tool_manifest(object())
    assert check.status == STATUS_DISABLED


async def test_check_uses_settings(
    manifest_settings, monkeypatch, tmp_path: Path
) -> None:
    from wet import server as srv

    seen: list[SigstoreVerifier] = []
    real_verify = tm.verify_manifest

    def _spy(data, **kwargs):
        seen.append(kwargs.pop("verifier"))
        return real_verify(data, verifier=_FakeVerifier(), **kwargs)

    monkeypatch.setattr(tm, "verify_manifest", _spy)
    manifest_settings.tool_manifest_verify = "warn"
    check = await check_tool_manifest(srv.mcp)
    assert check.status == STATUS_MISSING_BUNDLE
    assert check.bundle == str(tm.default_bundle_path())
    assert seen[0].trusted_root is None

    bundle = _bundle(tmp_path)
    root = tmp_path / "root.json"
    manifest_settings.tool_manifest_bundle = str(bundle)
    manifest_settings.tool_manifest_trusted_root = str(root)
    manifest_settings.tool_manifest_verify = " Strict "
    check = await check_tool_manifest(srv.mcp)
    assert check.status == STATUS_VERIFIED
    assert check.mode == "strict"
    assert seen[1].trusted_root == root


async def test_strict_startup_refuses_to_start(manifest_settings) -> None:
    from wet import server as srv

    manifest_settings.tool_manifest_verify = "strict"
    with pytest.raises(ManifestVerificationError, match="missing bundle"):
        await srv._lifespan_startup()


async def test_bad_mode_value_raises_even_from_the_startup_check(
    manifest_settings,
) -> None:
    """A typo in the mode is a configuration error, not a status ``error``."""
    from wet import server as srv

    manifest_settings.tool_manifest_verify = "stric"
    with pytest.raises(ManifestVerificationError, match="off, warn or strict"):
        await check_tool_manifest(srv.mcp, verifier=_FakeVerifier())


class _OddVerifier:
    """A verifier that breaks with an exception the check does not know."""

    cached = False

    def verify(self, artifact, bundle, *, identity, issuer):
        raise LookupError("verifier blew up")


@pytest.mark.parametrize("stage", ["build", "verify"])
async def test_warn_mode_reports_unexpected_errors(
    manifest_settings, monkeypatch, tmp_path: Path, stage: str
) -> None:
    from wet import server as srv

    if stage == "build":

        async def _broken(server):
            raise ZeroDivisionError("listing tools failed")

        monkeypatch.setattr(tm, "build_manifest", _broken)
    manifest_settings.tool_manifest_bundle = str(_bundle(tmp_path))
    manifest_settings.tool_manifest_verify = "warn"
    check = await check_tool_manifest(srv.mcp, verifier=_OddVerifier())
    assert check.status == "error"
    assert check.verified is False
    expected = "ZeroDivisionError" if stage == "build" else "LookupError"
    assert expected in check.detail


async def test_strict_mode_fails_closed_on_unexpected_errors(
    manifest_settings, tmp_path: Path
) -> None:
    from wet import server as srv

    manifest_settings.tool_manifest_bundle = str(_bundle(tmp_path))
    manifest_settings.tool_manifest_verify = "strict"
    with pytest.raises(ManifestVerificationError, match="error: LookupError"):
        await check_tool_manifest(srv.mcp, verifier=_OddVerifier())


async def test_warn_startup_survives_an_unexpected_error(
    manifest_settings, monkeypatch
) -> None:
    from wet import server as srv

    async def _broken(server):
        raise ZeroDivisionError("listing tools failed")

    monkeypatch.setattr(tm, "build_manifest", _broken)
    manifest_settings.tool_manifest_verify = "warn"
    checks: list = []
    real_check = tm.check_tool_manifest

    async def _spy(server, **kwargs):
        checks.append(await real_check(server, **kwargs))
        return checks[-1]

    monkeypatch.setattr(tm, "check_tool_manifest", _spy)

    class _Stop(Exception):
        pass

    def _stop(*args, **kwargs):
        raise _Stop

    # Stop the startup right after the manifest check.
    monkeypatch.setattr(srv, "_detect_gh_token", _stop)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(_Stop):
        await srv._lifespan_startup()
    assert [c.status for c in checks] == ["error"]


def test_cli_manifest_show_and_verify(
    manifest_settings, tmp_path: Path, capsysbinary, fake_sigstore
) -> None:
    import asyncio

    from wet import server as srv
    from wet.cli import main

    expected = manifest_bytes(asyncio.run(build_manifest(srv.mcp)))
    target = tmp_path / "manifest.json"
    assert main(["manifest", "show", "--output", str(target)]) == 0
    assert target.read_bytes() == expected
    capsysbinary.readouterr()
    assert main(["manifest", "show"]) == 0
    assert capsysbinary.readouterr().out == expected

    bundle = _bundle(tmp_path, _fake_bundle(expected))
    code = main(["manifest", "verify", "--bundle", str(bundle)])
    out = json.loads(capsysbinary.readouterr().out)
    assert code == 0
    assert out["status"] == STATUS_VERIFIED
    assert out["digest"] == manifest_digest(expected)

    code = main(
        [
            "manifest",
            "verify",
            "--bundle",
            str(bundle),
            "--identity",
            "intruder@example.invalid",
            "--issuer",
            ISSUER,
        ]
    )
    out = json.loads(capsysbinary.readouterr().out)
    assert code == 1
    assert out["status"] == STATUS_IDENTITY_MISMATCH

    root = tmp_path / "trusted_root.json"
    root.write_text("trusted-root", encoding="utf-8")
    fake_sigstore.offline = True
    code = main(
        ["manifest", "verify", "--bundle", str(bundle), "--trusted-root", str(root)]
    )
    out = json.loads(capsysbinary.readouterr().out)
    assert code == 0
    assert out["status"] == STATUS_VERIFIED_CACHED
