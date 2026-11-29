"""Tests for local file conversion via convert_local_files."""

import json

import pytest

from wet.sources.crawler import convert_local_files


async def test_convert_local_files_txt(tmp_path):
    f = tmp_path / "test.txt"
    f.write_text("Hello, world!")
    result = await convert_local_files([str(f)])
    data = json.loads(result)
    assert len(data) == 1
    assert "Hello" in data[0]["content"]
    assert data[0]["path"] == str(f)
    assert data[0]["title"] == "test.txt"


async def test_convert_local_files_nonexistent():
    result = await convert_local_files(["/nonexistent/file.pdf"])
    data = json.loads(result)
    assert len(data) == 1
    assert "error" in data[0]


async def test_convert_local_files_csv(tmp_path):
    f = tmp_path / "data.csv"
    f.write_text("name,age\nAlice,30\nBob,25")
    result = await convert_local_files([str(f)])
    data = json.loads(result)
    assert len(data) == 1
    assert "Alice" in data[0]["content"]


async def test_convert_local_files_max_files():
    paths = [f"/tmp/file{i}.txt" for i in range(11)]
    result = await convert_local_files(paths)
    assert "Error" in result
    assert "Maximum" in result


async def test_convert_local_files_multiple(tmp_path):
    f1 = tmp_path / "a.txt"
    f1.write_text("First file")
    f2 = tmp_path / "b.txt"
    f2.write_text("Second file")
    result = await convert_local_files([str(f1), str(f2)])
    data = json.loads(result)
    assert len(data) == 2
    assert all("content" in d for d in data)


async def test_convert_local_files_rejects_sensitive_paths(tmp_path):
    secret_dir = tmp_path / ".wet"
    secret_dir.mkdir()
    secret_file = secret_dir / "config.toml"
    secret_file.write_text("secret_key = '123'")
    result = await convert_local_files([str(secret_file)])
    data = json.loads(result)
    assert len(data) == 1
    assert "error" in data[0]
    assert "Path rejected" in data[0]["error"]


@pytest.mark.parametrize(
    "relative",
    [
        ".n24q02m/wet/notes.txt",
        ".hull/notes.txt",
        "srv/users.toml",
    ],
)
async def test_convert_rejects_server_config_and_data(tmp_path, relative):
    """The stack's data dirs and users.toml (token hashes, roots) are never
    converted, wherever they sit."""
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text("token_hash = 'x'", encoding="utf-8")

    data = json.loads(await convert_local_files([str(target)]))

    assert data[0]["error"] == f"Path rejected: {target}"


async def test_convert_reads_a_config_toml_that_is_not_the_servers(
    tmp_path, monkeypatch
):
    """A config.toml that belongs to something else (a site generator, say)
    converts like any other file, from the working dir and the temp dir."""
    work = tmp_path / "site"
    work.mkdir()
    monkeypatch.chdir(work)
    in_cwd = work / "config.toml"
    in_cwd.write_text('baseURL = "https://example.org/"\n', encoding="utf-8")
    in_tmp = tmp_path / "theme" / "config.toml"
    in_tmp.parent.mkdir()
    in_tmp.write_text('title = "Theme defaults"\n', encoding="utf-8")

    data = json.loads(await convert_local_files([str(in_cwd), str(in_tmp)]))

    assert "baseURL" in data[0].get("content", ""), data[0]
    assert "Theme defaults" in data[1].get("content", ""), data[1]


@pytest.mark.parametrize(
    ("profile", "relative"),
    [
        (None, "wet/config.toml"),
        ("work", "wet/profiles/work/config.toml"),
        # Another profile's config belongs to this server too.
        ("work", "wet/config.toml"),
    ],
)
async def test_convert_refuses_the_servers_config_where_it_lives(
    tmp_path, monkeypatch, profile, relative
):
    """The server's own config is refused by its resolved location, also
    when N24Q02M_HOME or a profile moves it out of ~/.n24q02m."""
    monkeypatch.setenv("N24Q02M_HOME", str(tmp_path / "state"))
    if profile is not None:
        monkeypatch.setenv("WET_PROFILE", profile)
    target = tmp_path / "state" / relative
    target.parent.mkdir(parents=True)
    target.write_text("[server]\nauth = 'no-auth'\n", encoding="utf-8")

    data = json.loads(await convert_local_files([str(target)]))

    assert data[0]["error"] == f"Path rejected: {target}"


async def test_convert_refuses_the_configured_users_file(tmp_path, monkeypatch):
    """[server] users_file is refused by location, whatever its name."""
    from wet.runtime import reset_settings_cache, wet_config_dir

    members = tmp_path / "srv" / "members.toml"
    members.parent.mkdir()
    members.write_text("[users.alice]\ntoken_hash = 'x'\n", encoding="utf-8")
    config_dir = wet_config_dir()
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(
        f"[server]\nusers_file = '{members.as_posix()}'\n", encoding="utf-8"
    )
    reset_settings_cache()

    try:
        data = json.loads(await convert_local_files([str(members)]))
    finally:
        reset_settings_cache()

    assert data[0]["error"] == f"Path rejected: {members}"


async def test_convert_refuses_local_paths_while_config_is_unreadable(tmp_path):
    """A config.toml that cannot be parsed hides which users_file applies, so
    no local path is read until it is fixed."""
    from wet.runtime import reset_settings_cache, wet_config_dir

    config_dir = wet_config_dir()
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text("[server\n", encoding="utf-8")
    note = tmp_path / "notes.txt"
    note.write_text("plain notes", encoding="utf-8")
    reset_settings_cache()

    try:
        data = json.loads(await convert_local_files([str(note)]))
    finally:
        reset_settings_cache()

    assert data[0]["error"] == f"Path rejected: {note}"


async def test_convert_refuses_the_credential_store(tmp_path, monkeypatch):
    """The credential database is refused where WET_HULL_DB puts it, with its
    SQLite sidecar files."""
    store = tmp_path / "srv" / "creds.db"
    monkeypatch.setenv("WET_HULL_DB", str(store))
    store.parent.mkdir()
    targets = [store, store.with_name("creds.db-wal")]
    for target in targets:
        target.write_text("api_key = 'x'\n", encoding="utf-8")

    data = json.loads(await convert_local_files([str(t) for t in targets]))

    assert [item.get("error") for item in data] == [
        f"Path rejected: {t}" for t in targets
    ]


async def test_convert_default_allowlist_excludes_rest_of_home(tmp_path, monkeypatch):
    """Without CONVERT_ALLOWED_DIRS only the working dir and temp dir are readable."""
    home = tmp_path / "home"
    work = home / "project"
    docs = home / "Documents"
    sys_tmp = tmp_path / "systmp"
    for d in (work, docs, sys_tmp):
        d.mkdir(parents=True)
    inside = work / "notes.txt"
    inside.write_text("inside the workspace")
    elsewhere = docs / "private.txt"
    elsewhere.write_text("elsewhere under home")
    in_tmp = sys_tmp / "scratch.txt"
    in_tmp.write_text("in the temp dir")

    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(sys_tmp))
    monkeypatch.chdir(work)
    monkeypatch.setattr("wet.config.settings.convert_allowed_dirs", "")

    data = json.loads(
        await convert_local_files([str(inside), str(elsewhere), str(in_tmp)])
    )

    assert "content" in data[0]
    assert "Path rejected" in data[1]["error"]
    assert "content" in data[2]


async def test_convert_explicit_allowlist_overrides_default(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = home / "project"
    docs = home / "Documents"
    for d in (work, docs):
        d.mkdir(parents=True)
    target = docs / "report.txt"
    target.write_text("opted in")

    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    monkeypatch.chdir(work)
    monkeypatch.setattr("wet.config.settings.convert_allowed_dirs", str(docs))

    data = json.loads(await convert_local_files([str(target)]))

    assert "content" in data[0]


async def test_extract_tool_convert_reports_unconvertible_files_per_path(tmp_path):
    """Through the MCP tool: a file markitdown cannot read becomes that path's
    error entry, and the other files in the call are still converted."""
    from structured import payload

    from wet.server import extract

    good = tmp_path / "notes.txt"
    good.write_text("Meeting notes")
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\x00\x01\x02\xff\xfe")

    result = await extract(action="convert", paths=[str(good), str(binary)])

    items = payload(result)["results"]
    assert items[0]["title"] == "notes.txt"
    assert "Meeting notes" in items[0]["content"]
    assert items[1]["path"] == str(binary)
    assert "content" not in items[1]
    assert items[1]["error"]
