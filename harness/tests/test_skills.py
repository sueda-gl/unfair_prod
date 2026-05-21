"""Tests for the skill subsystem (harness.skills).

Coverage:
- Filesystem loader: SKILL.md frontmatter + body + references eagerly loaded.
- Filesystem loader: ``scripts/`` and ``templates/`` deliberately ignored.
- Filesystem loader: missing SKILL.md raises FileNotFoundError.
- Filesystem loader: missing ``name`` / ``version`` frontmatter raises ValueError.
- Filesystem loader: missing frontmatter block yields empty dict, full body.
- ``parse_frontmatter`` standalone: vendored Hermes contract — leading ---,
  trailing closing ---, malformed YAML falls back to key:value splitting.
- Registry: load/list/unload/clear per agent.
- Registry: per-agent isolation (alex's skills do not appear in sam's list).
- Registry: deterministic list_loaded order (sorted by skill name).
- Registry: load_skill replaces a prior skill with the same name.
- URL loader: ``httpx.MockTransport`` publishes manifest + files, loader fetches.
- URL loader: cache hit — same version skips per-file fetch.
- URL loader: cache miss — bumped version re-fetches.
- URL loader: refresh() drops cache and re-fetches.
- URL loader: directory traversal in manifest file paths is rejected.
- URL loader: missing ``SKILL.md`` in manifest files list is rejected.
- URL loader: stale files (renamed across versions) are pruned from cache.
- URL loader source=url tag survives — the returned Skill has source=url + source_url.
- Skill dataclass: frozen (cannot reassign fields).
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from harness.skills import (
    FilesystemSkillLoader,
    Skill,
    SkillRegistry,
    URLSkillLoader,
    parse_frontmatter,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "skills"


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def tilegame_home(tmp_path: Path, monkeypatch) -> Path:
    """Point TILEGAME_HOME at a fresh tmp dir for the duration of the test."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def fs_loader() -> FilesystemSkillLoader:
    return FilesystemSkillLoader()


@pytest.fixture
def example_skill_dir() -> Path:
    return FIXTURES_DIR / "example"


# --------------------------------------------------------------------------- #
# parse_frontmatter — Hermes vendored contract
# --------------------------------------------------------------------------- #


def test_parse_frontmatter_basic():
    raw = "---\nname: foo\nversion: 1.0.0\n---\n\n# Body\nhello\n"
    fm, body = parse_frontmatter(raw)
    assert fm == {"name": "foo", "version": "1.0.0"}
    assert body.lstrip().startswith("# Body")


def test_parse_frontmatter_no_leading_dashes_means_no_frontmatter():
    raw = "# Body only\nhello\n"
    fm, body = parse_frontmatter(raw)
    assert fm == {}
    assert body == raw


def test_parse_frontmatter_unterminated_block_yields_empty():
    raw = "---\nname: foo\nno closing dashes\nhello body\n"
    fm, body = parse_frontmatter(raw)
    assert fm == {}
    # When the closing --- is missing, the parser returns the original content
    # as the body (per Hermes contract — skill_utils.py:64-70).
    assert body == raw


def test_parse_frontmatter_malformed_yaml_falls_back_to_kv_split():
    # Tab indentation + unbalanced quote — Hermes' fallback path covers this.
    raw = "---\nname: foo\ndescription: 'oops\n---\n\nBody\n"
    fm, _ = parse_frontmatter(raw)
    # The fallback parser splits each line on the first colon.
    assert fm.get("name") == "foo"


def test_parse_frontmatter_nested_yaml_round_trips():
    raw = (
        "---\n"
        "name: foo\n"
        "version: 1.0.0\n"
        "metadata:\n"
        "  tags: [a, b]\n"
        "---\n\nbody\n"
    )
    fm, _ = parse_frontmatter(raw)
    assert fm["name"] == "foo"
    assert fm["metadata"] == {"tags": ["a", "b"]}


# --------------------------------------------------------------------------- #
# FilesystemSkillLoader
# --------------------------------------------------------------------------- #


def test_filesystem_loader_parses_fixture_skill(
    fs_loader: FilesystemSkillLoader, example_skill_dir: Path
):
    skill = fs_loader.load(example_skill_dir)
    assert skill.name == "tilegame-strategy"
    assert skill.version == "1.0.0"
    assert skill.description == "Strategy and API guide for the tile-eating game."
    assert skill.scope == "per_agent"
    assert skill.source == "filesystem"
    assert skill.source_url is None
    # Body must contain the content but not the closing frontmatter ---.
    assert "# Tilegame Strategy" in skill.content
    assert "---" not in skill.content[:5]
    # Frontmatter is exposed for forward-compat.
    assert skill.frontmatter["name"] == "tilegame-strategy"


def test_filesystem_loader_loads_references_eagerly(
    fs_loader: FilesystemSkillLoader, example_skill_dir: Path
):
    skill = fs_loader.load(example_skill_dir)
    # Both reference files are loaded with relative paths as keys.
    assert "rules.md" in skill.references
    assert "moves.md" in skill.references
    assert "Tilegame Rules" in skill.references["rules.md"]
    assert "Move Format" in skill.references["moves.md"]


def test_filesystem_loader_ignores_scripts_and_templates(
    fs_loader: FilesystemSkillLoader, example_skill_dir: Path
):
    # The fixture has scripts/ and templates/ directories; references must
    # not contain anything from them. Per role anti-pattern.
    skill = fs_loader.load(example_skill_dir)
    assert all("scripts" not in k for k in skill.references)
    assert all("templates" not in k for k in skill.references)


def test_filesystem_loader_raises_on_missing_skill_md(
    fs_loader: FilesystemSkillLoader, tmp_path: Path
):
    empty_dir = tmp_path / "no_skill"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError):
        fs_loader.load(empty_dir)


def test_filesystem_loader_raises_on_missing_name(
    fs_loader: FilesystemSkillLoader, tmp_path: Path
):
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nversion: 1.0.0\n---\n\n# Body\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="name"):
        fs_loader.load(skill_dir)


def test_filesystem_loader_raises_on_missing_version(
    fs_loader: FilesystemSkillLoader, tmp_path: Path
):
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: foo\n---\n\n# Body\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="version"):
        fs_loader.load(skill_dir)


def test_filesystem_loader_handles_nested_reference_paths(
    fs_loader: FilesystemSkillLoader, tmp_path: Path
):
    skill_dir = tmp_path / "nested"
    (skill_dir / "references" / "moves").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: nested\nversion: 1.0.0\n---\n\nBody\n", encoding="utf-8"
    )
    (skill_dir / "references" / "moves" / "eating.md").write_text(
        "# Eating\n", encoding="utf-8"
    )
    (skill_dir / "references" / "top.md").write_text("# Top\n", encoding="utf-8")
    skill = fs_loader.load(skill_dir)
    assert skill.references["top.md"] == "# Top\n"
    assert skill.references["moves/eating.md"] == "# Eating\n"


def test_filesystem_loader_scope_defaults_to_per_agent(
    fs_loader: FilesystemSkillLoader, tmp_path: Path
):
    skill_dir = tmp_path / "default_scope"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: foo\nversion: 1.0.0\n---\n\nBody\n", encoding="utf-8"
    )
    skill = fs_loader.load(skill_dir)
    assert skill.scope == "per_agent"


# --------------------------------------------------------------------------- #
# Skill dataclass
# --------------------------------------------------------------------------- #


def test_skill_is_frozen():
    skill = Skill(name="x", version="1", description="", content="")
    with pytest.raises((AttributeError, TypeError)):
        skill.name = "mutated"  # type: ignore[misc]


def test_skill_default_field_values():
    skill = Skill(name="x", version="1", description="d", content="body")
    assert skill.frontmatter == {}
    assert skill.references == {}
    assert skill.scope == "per_agent"
    assert skill.source == "filesystem"
    assert skill.source_url is None


# --------------------------------------------------------------------------- #
# SkillRegistry — filesystem
# --------------------------------------------------------------------------- #


def test_registry_load_and_list(example_skill_dir: Path):
    reg = SkillRegistry()
    skill = reg.load_skill("alex", example_skill_dir)
    assert skill.name == "tilegame-strategy"
    listed = reg.list_loaded("alex")
    assert len(listed) == 1
    assert listed[0].name == "tilegame-strategy"


def test_registry_per_agent_isolation(example_skill_dir: Path):
    reg = SkillRegistry()
    reg.load_skill("alex", example_skill_dir)
    assert reg.list_loaded("alex")
    assert reg.list_loaded("sam") == []


def test_registry_list_loaded_sorted_by_name(tmp_path: Path):
    """Multiple skills in the registry return sorted by name for determinism."""
    reg = SkillRegistry()
    for slug in ("zebra", "alpha", "mango"):
        d = tmp_path / slug
        d.mkdir()
        (d / "SKILL.md").write_text(
            f"---\nname: {slug}\nversion: 1.0.0\n---\n\nBody\n",
            encoding="utf-8",
        )
        reg.load_skill("alex", d)
    names = [s.name for s in reg.list_loaded("alex")]
    assert names == ["alpha", "mango", "zebra"]


def test_registry_load_replaces_same_name(tmp_path: Path):
    """Loading a skill with an already-loaded name replaces the prior entry."""
    reg = SkillRegistry()
    d = tmp_path / "skill"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: foo\nversion: 1.0.0\n---\n\nv1 body\n", encoding="utf-8"
    )
    reg.load_skill("alex", d)

    # Bump the version on disk and reload — same name, different content.
    (d / "SKILL.md").write_text(
        "---\nname: foo\nversion: 2.0.0\n---\n\nv2 body\n", encoding="utf-8"
    )
    reg.load_skill("alex", d)

    listed = reg.list_loaded("alex")
    assert len(listed) == 1
    assert listed[0].version == "2.0.0"
    assert "v2 body" in listed[0].content


def test_registry_unload(example_skill_dir: Path):
    reg = SkillRegistry()
    reg.load_skill("alex", example_skill_dir)
    assert reg.unload_skill("alex", "tilegame-strategy") is True
    assert reg.list_loaded("alex") == []
    # Unload a name that isn't loaded → False.
    assert reg.unload_skill("alex", "tilegame-strategy") is False


def test_registry_clear(example_skill_dir: Path):
    reg = SkillRegistry()
    reg.load_skill("alex", example_skill_dir)
    reg.clear("alex")
    assert reg.list_loaded("alex") == []


def test_registry_requires_agent_id(example_skill_dir: Path):
    reg = SkillRegistry()
    with pytest.raises(ValueError):
        reg.load_skill("", example_skill_dir)


def test_registry_accepts_string_path_too(example_skill_dir: Path):
    """Path-like strings are coerced to ``Path`` by the registry."""
    reg = SkillRegistry()
    reg.load_skill("alex", str(example_skill_dir))
    assert reg.list_loaded("alex")[0].name == "tilegame-strategy"


# --------------------------------------------------------------------------- #
# URL loader — httpx.MockTransport
# --------------------------------------------------------------------------- #


def _build_mock_skill_server(
    files: dict[str, str | bytes],
    *,
    base_path: str = "/skill",
    on_request: list[str] | None = None,
) -> httpx.MockTransport:
    """Build an ``httpx.MockTransport`` that serves a skill bundle.

    Args:
        files: mapping of file path (relative to base_path) → content. The
            manifest must be at ``skill.json``.
        base_path: the path prefix for the skill (e.g. ``/skill`` so the URL
            is ``http://server/skill``).
        on_request: optional list to record each requested path (for testing
            cache behavior).
    """
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if on_request is not None:
            on_request.append(path)
        # Strip the leading base_path to find the file key.
        prefix = f"{base_path}/"
        if not path.startswith(prefix):
            return httpx.Response(404, text=f"Path {path} not under {base_path}")
        rel = path[len(prefix):]
        if rel not in files:
            return httpx.Response(404, text=f"No such file: {rel}")

        body = files[rel]
        if rel.endswith(".json"):
            if isinstance(body, (bytes, bytearray)):
                body = body.decode("utf-8")
            return httpx.Response(200, json=json.loads(body) if isinstance(body, str) else body)
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, content=body)

    return httpx.MockTransport(handler)


def _basic_skill_files(version: str = "1.0.0") -> dict[str, str]:
    """Return a minimal valid skill bundle (manifest + SKILL.md + one reference)."""
    manifest = {
        "name": "remote-strategy",
        "version": version,
        "description": f"Remote strategy v{version}",
        "files": ["SKILL.md", "references/notes.md"],
    }
    skill_md = (
        f"---\nname: remote-strategy\nversion: {version}\n"
        f"description: Remote strategy v{version}\nscope: per_agent\n---\n\n"
        f"# Remote strategy v{version}\nBody here.\n"
    )
    return {
        "skill.json": json.dumps(manifest),
        "SKILL.md": skill_md,
        "references/notes.md": f"# Notes v{version}\n",
    }


def test_url_loader_fetches_manifest_and_files(tilegame_home: Path):
    files = _basic_skill_files()
    transport = _build_mock_skill_server(files)
    client = httpx.Client(transport=transport, base_url="http://server")

    loader = URLSkillLoader(client=client)
    skill = loader.load("alex", "http://server/skill")
    assert skill.name == "remote-strategy"
    assert skill.version == "1.0.0"
    assert skill.source == "url"
    assert skill.source_url == "http://server/skill"
    assert "Remote strategy v1.0.0" in skill.content
    assert "notes.md" in skill.references

    # Files were written to the per-agent cache.
    cache_dir = tilegame_home / "agents" / "alex" / "skills" / "remote-strategy"
    assert (cache_dir / "SKILL.md").exists()
    assert (cache_dir / "references" / "notes.md").exists()
    assert (cache_dir / "skill.json").exists()


def test_url_loader_cache_hit_skips_file_fetch(tilegame_home: Path):
    files = _basic_skill_files()
    requests: list[str] = []
    transport = _build_mock_skill_server(files, on_request=requests)
    client = httpx.Client(transport=transport, base_url="http://server")
    loader = URLSkillLoader(client=client)

    loader.load("alex", "http://server/skill")
    requests_after_first = list(requests)
    # First load fetched manifest + 2 files = 3 requests.
    assert len(requests_after_first) == 3

    loader.load("alex", "http://server/skill")
    # Second load fetches manifest only — version matches, file fetches skipped.
    new_requests = requests[len(requests_after_first):]
    assert new_requests == ["/skill/skill.json"]


def test_url_loader_version_bump_triggers_redownload(tilegame_home: Path):
    requests: list[str] = []
    files_v1 = _basic_skill_files("1.0.0")
    transport_v1 = _build_mock_skill_server(files_v1, on_request=requests)
    client_v1 = httpx.Client(transport=transport_v1, base_url="http://server")
    URLSkillLoader(client=client_v1).load("alex", "http://server/skill")

    # First load: manifest + 2 files.
    assert len(requests) == 3

    # Now publish v2 and load again; should re-fetch everything.
    requests.clear()
    files_v2 = _basic_skill_files("2.0.0")
    transport_v2 = _build_mock_skill_server(files_v2, on_request=requests)
    client_v2 = httpx.Client(transport=transport_v2, base_url="http://server")
    skill = URLSkillLoader(client=client_v2).load("alex", "http://server/skill")
    assert skill.version == "2.0.0"
    assert "Remote strategy v2.0.0" in skill.content
    # Manifest + 2 files = 3 requests on bump.
    assert len(requests) == 3


def test_url_loader_refresh_forces_redownload(tilegame_home: Path):
    requests: list[str] = []
    files = _basic_skill_files()
    transport = _build_mock_skill_server(files, on_request=requests)
    client = httpx.Client(transport=transport, base_url="http://server")
    loader = URLSkillLoader(client=client)

    loader.load("alex", "http://server/skill")
    assert len(requests) == 3

    # refresh() should bypass the version cache even though nothing changed.
    requests.clear()
    skill = loader.refresh("alex", "http://server/skill")
    assert skill.version == "1.0.0"
    # Manifest + 2 files re-fetched.
    assert len(requests) == 3


def test_url_loader_rejects_directory_traversal(tilegame_home: Path):
    manifest = {
        "name": "evil",
        "version": "1.0.0",
        "files": ["SKILL.md", "../../etc/passwd"],
    }
    skill_md = "---\nname: evil\nversion: 1.0.0\n---\n\nBody\n"
    files = {
        "skill.json": json.dumps(manifest),
        "SKILL.md": skill_md,
        "../../etc/passwd": "root:x:0:0\n",
    }
    transport = _build_mock_skill_server(files)
    client = httpx.Client(transport=transport, base_url="http://server")
    loader = URLSkillLoader(client=client)
    with pytest.raises(ValueError, match="escapes"):
        loader.load("alex", "http://server/skill")


def test_url_loader_requires_skill_md_in_manifest(tilegame_home: Path):
    manifest = {
        "name": "broken",
        "version": "1.0.0",
        "files": ["references/notes.md"],
    }
    files = {
        "skill.json": json.dumps(manifest),
        "references/notes.md": "# Notes\n",
    }
    transport = _build_mock_skill_server(files)
    client = httpx.Client(transport=transport, base_url="http://server")
    loader = URLSkillLoader(client=client)
    with pytest.raises(ValueError, match="SKILL.md"):
        loader.load("alex", "http://server/skill")


def test_url_loader_requires_name_and_version_in_manifest(tilegame_home: Path):
    manifest = {"files": ["SKILL.md"]}  # missing name, version
    files = {"skill.json": json.dumps(manifest), "SKILL.md": "body"}
    transport = _build_mock_skill_server(files)
    client = httpx.Client(transport=transport, base_url="http://server")
    loader = URLSkillLoader(client=client)
    with pytest.raises(ValueError, match="name"):
        loader.load("alex", "http://server/skill")


def test_url_loader_prunes_stale_files_on_version_bump(tilegame_home: Path):
    """A reference that disappears across versions is removed from the cache."""
    # v1 ships rules.md.
    manifest_v1 = {
        "name": "evolving",
        "version": "1.0.0",
        "files": ["SKILL.md", "references/rules.md"],
    }
    files_v1 = {
        "skill.json": json.dumps(manifest_v1),
        "SKILL.md": "---\nname: evolving\nversion: 1.0.0\n---\n\nBody\n",
        "references/rules.md": "# Rules\n",
    }
    transport_v1 = _build_mock_skill_server(files_v1)
    URLSkillLoader(client=httpx.Client(transport=transport_v1)).load(
        "alex", "http://server/skill"
    )
    cache_dir = tilegame_home / "agents" / "alex" / "skills" / "evolving"
    assert (cache_dir / "references" / "rules.md").exists()

    # v2 renames rules.md → play.md.
    manifest_v2 = {
        "name": "evolving",
        "version": "2.0.0",
        "files": ["SKILL.md", "references/play.md"],
    }
    files_v2 = {
        "skill.json": json.dumps(manifest_v2),
        "SKILL.md": "---\nname: evolving\nversion: 2.0.0\n---\n\nBody2\n",
        "references/play.md": "# Play\n",
    }
    transport_v2 = _build_mock_skill_server(files_v2)
    URLSkillLoader(client=httpx.Client(transport=transport_v2)).load(
        "alex", "http://server/skill"
    )
    assert (cache_dir / "references" / "play.md").exists()
    # Stale rules.md must be gone — _clear_stale_files trims it.
    assert not (cache_dir / "references" / "rules.md").exists()


def test_url_loader_cache_lives_under_agent_dir(tilegame_home: Path):
    """The cache dir is scoped per agent — two agents do not share cache files."""
    files = _basic_skill_files()
    transport = _build_mock_skill_server(files)
    loader = URLSkillLoader(client=httpx.Client(transport=transport))

    loader.load("alex", "http://server/skill")
    loader.load("sam", "http://server/skill")

    alex_dir = tilegame_home / "agents" / "alex" / "skills" / "remote-strategy"
    sam_dir = tilegame_home / "agents" / "sam" / "skills" / "remote-strategy"
    assert alex_dir.exists()
    assert sam_dir.exists()
    assert alex_dir != sam_dir


# --------------------------------------------------------------------------- #
# SkillRegistry — URL routing and refresh
# --------------------------------------------------------------------------- #


def test_registry_routes_http_url_to_url_loader(tilegame_home: Path):
    files = _basic_skill_files()
    transport = _build_mock_skill_server(files)
    url_loader = URLSkillLoader(client=httpx.Client(transport=transport))
    reg = SkillRegistry(url_loader=url_loader)
    skill = reg.load_skill("alex", "http://server/skill")
    assert skill.source == "url"
    assert skill.name == "remote-strategy"


def test_registry_refresh_picks_up_new_version(tilegame_home: Path):
    # v1 first.
    files_v1 = _basic_skill_files("1.0.0")
    transport_v1 = _build_mock_skill_server(files_v1)
    url_loader_v1 = URLSkillLoader(client=httpx.Client(transport=transport_v1))
    reg = SkillRegistry(url_loader=url_loader_v1)
    skill_v1 = reg.load_skill("alex", "http://server/skill")
    assert skill_v1.version == "1.0.0"

    # Now bump and refresh.
    files_v2 = _basic_skill_files("2.0.0")
    transport_v2 = _build_mock_skill_server(files_v2)
    reg._url_loader = URLSkillLoader(client=httpx.Client(transport=transport_v2))
    skill_v2 = reg.refresh("alex", "http://server/skill")
    assert skill_v2.version == "2.0.0"
    assert reg.list_loaded("alex")[0].version == "2.0.0"


def test_registry_https_also_routes_to_url_loader(tilegame_home: Path):
    files = _basic_skill_files()
    transport = _build_mock_skill_server(files)
    url_loader = URLSkillLoader(client=httpx.Client(transport=transport))
    reg = SkillRegistry(url_loader=url_loader)
    skill = reg.load_skill("alex", "https://server/skill")
    assert skill.source == "url"


# --------------------------------------------------------------------------- #
# End-to-end: PromptBuilder contract — Skill.content + Skill.name
# --------------------------------------------------------------------------- #


def test_skill_contract_for_prompt_builder(example_skill_dir: Path):
    """Confirm the Skill object exposes the attributes PromptBuilder reads.

    `harness.prompt.builder.PromptBuilder._skills_section` reads ``.content``
    (and tolerates a bare string). The skill-builder ↔ context-builder contract
    is: ``.content`` is a string suitable for direct prompt injection, and
    ``.name`` is available for header rendering.
    """
    reg = SkillRegistry()
    reg.load_skill("alex", example_skill_dir)
    skills = reg.list_loaded("alex")
    assert all(isinstance(s.content, str) and s.content for s in skills)
    assert all(isinstance(s.name, str) and s.name for s in skills)


# --------------------------------------------------------------------------- #
# httpx contract guardrail — make sure we're testing what callers will see.
# --------------------------------------------------------------------------- #


def test_url_loader_construction_default_client(tilegame_home: Path):
    """URLSkillLoader builds its own httpx.Client when none is provided."""
    loader = URLSkillLoader()
    assert isinstance(loader._client, httpx.Client)
