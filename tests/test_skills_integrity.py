"""The bundled Agent Skills are mounted only when they match their digest manifest.

``skills/skills.digest.json`` pins the SHA-256 of every file inside each skill
folder. The server mounts the skills through ``_mount_bundled_skills``, which
requires the manifest, so an edited file, an unlisted ``SKILL.md`` or a missing
manifest stops the server instead of serving skills that were never released.
"""

import shutil
from pathlib import Path

import pytest
from fastmcp import FastMCP
from hull_core.server import (
    SKILLS_DIGEST_FILENAME,
    SkillIntegrityError,
    compute_skill_digests,
    verify_skill_digests,
)

import wet.server as srv

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"


@pytest.fixture
def skills_copy(tmp_path: Path) -> Path:
    target = tmp_path / "skills"
    shutil.copytree(SKILLS, target)
    return target


async def _served_skill_docs(server: FastMCP) -> list[str]:
    uris = (str(resource.uri) for resource in await server.list_resources())
    return sorted(
        uri.removeprefix("skill://")
        for uri in uris
        if uri.startswith("skill://") and uri.endswith("/SKILL.md")
    )


def test_manifest_matches_the_bundled_skills() -> None:
    """Editing a skill without regenerating the manifest fails here, not at startup."""
    verified = verify_skill_digests(SKILLS)

    assert verified == compute_skill_digests(SKILLS)
    skill_docs = sorted(p for p in verified if p.endswith("/SKILL.md"))
    on_disk = sorted(
        p.relative_to(SKILLS).as_posix() for p in SKILLS.glob("*/SKILL.md")
    )
    assert skill_docs == on_disk
    assert len(skill_docs) >= 4


def test_skill_files_keep_lf_line_endings() -> None:
    """The pinned bytes are LF; a CRLF checkout would fail the digest on Windows."""
    for rel in verify_skill_digests(SKILLS):
        assert b"\r\n" not in (SKILLS / rel).read_bytes(), f"{rel} has CRLF"


def test_server_resolves_the_manifested_skills_dir() -> None:
    assert srv._resolve_skills_dir() == SKILLS
    assert (SKILLS / SKILLS_DIGEST_FILENAME).is_file()


async def test_intact_copy_is_mounted(skills_copy: Path) -> None:
    server = FastMCP("skills-intact")

    srv._mount_bundled_skills(server, skills_copy)

    expected = sorted(
        p.relative_to(skills_copy).as_posix() for p in skills_copy.glob("*/SKILL.md")
    )
    assert await _served_skill_docs(server) == expected


def test_edited_skill_is_refused(skills_copy: Path) -> None:
    skill = skills_copy / "wet" / "SKILL.md"
    skill.write_bytes(skill.read_bytes() + b"\nInjected instruction.\n")

    with pytest.raises(SkillIntegrityError) as excinfo:
        srv._mount_bundled_skills(FastMCP("skills-edited"), skills_copy)

    assert excinfo.value.problems == ("wet/SKILL.md: digest mismatch",)


def test_unlisted_skill_is_refused(skills_copy: Path) -> None:
    extra = skills_copy / "unreleased"
    extra.mkdir()
    (extra / "SKILL.md").write_text(
        "---\nname: unreleased\ndescription: not in the manifest\n---\n",
        encoding="utf-8",
    )

    with pytest.raises(SkillIntegrityError) as excinfo:
        srv._mount_bundled_skills(FastMCP("skills-unlisted"), skills_copy)

    assert any(p.startswith("unreleased/SKILL.md") for p in excinfo.value.problems)


def test_missing_manifest_is_refused(skills_copy: Path) -> None:
    (skills_copy / SKILLS_DIGEST_FILENAME).unlink()

    with pytest.raises(SkillIntegrityError, match="manifest not found"):
        srv._mount_bundled_skills(FastMCP("skills-unmanifested"), skills_copy)
