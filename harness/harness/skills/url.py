# Tier 3 (new code mirroring Hermes' approach)
# Hermes has no HTTP-served skill loader. Its closest analog is the "hub install"
# pattern in tools/skill_manager_tool.py and hermes_hub_*, which downloads a
# tar/git archive from a configured hub URL into ~/.hermes/skills/. We don't
# vendor it because (a) the hub flow assumes a multi-skill catalog and depends
# on the entire Hermes skills-guard pipeline, (b) ADR-001 specifies a
# per-game-publishes-one-skill model where the URL points at the game server,
# and (c) the v2 trust model is "the game we connect to is the game we trust"
# rather than a hub-installer review.
"""HTTP-served skill loader.

Per ADR-001 ("REST + skill bundle for the game/harness boundary"), the game
server publishes its skill at an HTTP URL. The loader fetches a manifest plus
each declared file and caches the result on disk so subsequent loads are fast.

Manifest convention::

    GET <base_url>/skill.json
    →
    {
      "name": "tilegame-strategy",
      "version": "1.2.0",
      "description": "Strategy and API for the tilegame",
      "files": ["SKILL.md", "references/rules.md", "references/scoring.md"]
    }

Each declared file is fetched at ``<base_url>/<file_path>`` and written into the
on-disk cache at::

    <TILEGAME_HOME>/agents/<agent_id>/skills/<skill_name>/
        skill.json          # the manifest (used for version check on next load)
        SKILL.md
        references/...

After the fetch the loader hands the cache directory to
:class:`FilesystemSkillLoader`, so the on-disk shape and the
:meth:`FilesystemSkillLoader.load` contract stay identical regardless of how
the bytes arrived.

Version check: on a second load the cached ``skill.json`` is compared to the
fresh manifest. When the version field matches, the cached files are reused
(no per-file fetch). Per role anti-pattern: "No semver parsing — version is a
string; compare with ==".
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx

from harness.skills.types import Skill
from harness.state.db import get_tilegame_home

logger = logging.getLogger(__name__)

# Default HTTP timeout. Skills are small (markdown only), the game server is
# expected to be on the same machine or LAN, and the loader runs at session
# start — not on a hot path. 10s is generous; tests override.
_DEFAULT_TIMEOUT = 10.0

# Manifest filename — both the URL path (GET <base>/skill.json) and the
# on-disk cache file. Kept in lock-step intentionally; one source of truth.
_MANIFEST_FILENAME = "skill.json"


class URLSkillLoader:
    """Fetch and cache a skill bundle from an HTTP URL.

    Construction takes an ``httpx.Client`` so tests can inject
    :class:`httpx.MockTransport`. The client is owned by the caller — we don't
    close it (Hermes pattern: never close clients you didn't open, see
    ``hermes-agent/tools/microsoft_graph_client.py``).
    """

    def __init__(
        self,
        client: httpx.Client | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ):
        # When no client is injected we build one with the default transport;
        # the wiring layer (loop-builder) can supply a shared client with
        # connection pooling. Tests pass ``httpx.Client(transport=MockTransport(...))``.
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)
        self._timeout = timeout

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def load(self, agent_id: str, base_url: str) -> Skill:
        """Fetch the skill at ``base_url`` for ``agent_id`` and return a Skill.

        Caching is automatic: on a second call with the same ``base_url`` the
        manifest is re-fetched (cheap — tens of bytes), and if its ``version``
        matches the cached ``skill.json`` we skip the per-file fetches and
        load straight from disk.

        Args:
            agent_id: The agent owning this skill load. Cache lives under
                ``<TILEGAME_HOME>/agents/<agent_id>/skills/<skill_name>/`` to
                preserve per-agent isolation (no shared cache that one agent
                could poison for another).
            base_url: The base URL the game server publishes — e.g.
                ``http://localhost:8080/skill``. The loader appends
                ``/skill.json`` for the manifest and ``/<file>`` for each
                declared file.

        Returns:
            A :class:`Skill` with ``source="url"`` and ``source_url=base_url``.

        Raises:
            ValueError: Manifest is missing required keys, or declared file
                paths attempt directory traversal.
            httpx.HTTPError: Network/HTTP errors propagate; the caller decides
                whether to retry (loop-builder owns webhook re-pull retries).
        """
        if not agent_id:
            raise ValueError("agent_id is required")
        if not base_url:
            raise ValueError("base_url is required")

        base = base_url.rstrip("/")
        manifest = self._fetch_manifest(base)
        name = _required_manifest_str(manifest, "name")
        version = _required_manifest_str(manifest, "version")

        cache_dir = _cache_dir_for(agent_id, name)
        if _cache_matches_version(cache_dir, version):
            logger.info(
                "skill cache hit: agent_id=%s skill=%s version=%s (skipping fetch)",
                agent_id,
                name,
                version,
            )
        else:
            logger.info(
                "skill cache miss: agent_id=%s skill=%s version=%s — fetching from %s",
                agent_id,
                name,
                version,
                base,
            )
            self._download_skill(base, manifest, cache_dir)

        # Import locally — the registry imports url loader which imports filesystem
        # loader; an unconditional top-level import would not cycle today but keeping
        # the load path local keeps the module-import DAG narrow.
        from harness.skills.filesystem import FilesystemSkillLoader

        skill = FilesystemSkillLoader().load(cache_dir)
        # Tag the in-memory object with the URL provenance; the on-disk skill is
        # itself filesystem-shaped, so FilesystemSkillLoader returns source="filesystem".
        # We swap source/source_url here so the caller can tell where it came from.
        return _retag_as_url(skill, base_url)

    def refresh(self, agent_id: str, base_url: str) -> Skill:
        """Force a re-fetch ignoring the cached version.

        Used by the loop-builder's webhook trigger handler when the game
        signals a skill update (per role definition: "Re-pull on webhook
        signal — coordinate with loop-builder").
        """
        base = base_url.rstrip("/")
        cache_dir = _cache_dir_for_url(agent_id, base, self)
        # Drop the cached manifest so the version compare in ``load`` always
        # misses. Per-file content stays on disk — ``_download_skill`` will
        # overwrite as needed and ``_clear_stale_files`` will tidy anything
        # the new manifest no longer references.
        manifest_path = cache_dir / _MANIFEST_FILENAME
        if manifest_path.exists():
            manifest_path.unlink()
        return self.load(agent_id, base_url)

    # ------------------------------------------------------------------ #
    # Internal: HTTP
    # ------------------------------------------------------------------ #

    def _fetch_manifest(self, base: str) -> dict:
        """GET ``<base>/skill.json`` and return the parsed dict."""
        url = f"{base}/{_MANIFEST_FILENAME}"
        resp = self._client.get(url, timeout=self._timeout)
        resp.raise_for_status()
        manifest = resp.json()
        if not isinstance(manifest, dict):
            raise ValueError(f"Manifest at {url} is not a JSON object")
        return manifest

    def _fetch_file(self, base: str, rel_path: str) -> bytes:
        """GET ``<base>/<rel_path>`` and return the response bytes."""
        url = f"{base}/{rel_path}"
        resp = self._client.get(url, timeout=self._timeout)
        resp.raise_for_status()
        return resp.content

    # ------------------------------------------------------------------ #
    # Internal: download + cache
    # ------------------------------------------------------------------ #

    def _download_skill(self, base: str, manifest: dict, cache_dir: Path) -> None:
        """Fetch every file declared in the manifest into the cache dir."""
        files = manifest.get("files") or []
        if not isinstance(files, list):
            raise ValueError("Manifest 'files' must be a list of relative paths")
        if "SKILL.md" not in files:
            raise ValueError("Manifest 'files' must include 'SKILL.md'")

        cache_dir.mkdir(parents=True, exist_ok=True)

        downloaded: set[str] = set()
        for rel in files:
            if not isinstance(rel, str) or not rel.strip():
                raise ValueError(f"Invalid file entry in manifest: {rel!r}")
            rel = rel.strip()
            target = (cache_dir / rel).resolve()
            cache_dir_resolved = cache_dir.resolve()
            # Reject directory traversal — a malicious manifest could declare
            # ``../../etc/passwd`` and clobber arbitrary files. We refuse any
            # path that escapes the cache dir.
            if not _is_within(target, cache_dir_resolved):
                raise ValueError(
                    f"Manifest file {rel!r} escapes the skill cache dir; refusing"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self._fetch_file(base, rel))
            downloaded.add(rel)

        # Persist the manifest last — if anything above raised, the cache is
        # left in a partial state and the next call will miss the version
        # check and re-download. Stash the resolved ``_source_url`` alongside
        # the manifest so :func:`_cache_dir_for_url` can find the cache by URL
        # without re-fetching (a webhook refresh shouldn't pay double the
        # network cost). The underscore prefix marks it as a loader-private
        # field — the game server's manifest schema is unaffected.
        manifest_path = cache_dir / _MANIFEST_FILENAME
        on_disk = dict(manifest)
        on_disk["_source_url"] = base
        manifest_path.write_text(json.dumps(on_disk, indent=2), encoding="utf-8")

        _clear_stale_files(cache_dir, downloaded)


# ---------------------------------------------------------------------- #
# Helpers
# ---------------------------------------------------------------------- #


def _required_manifest_str(manifest: dict, key: str) -> str:
    """Pull a required string from the manifest, raising on missing/empty."""
    value = manifest.get(key)
    if value is None or not str(value).strip():
        raise ValueError(f"Skill manifest is missing required key '{key}'")
    return str(value).strip()


def _cache_dir_for(agent_id: str, skill_name: str) -> Path:
    """Return the per-agent cache directory for a skill name."""
    return get_tilegame_home() / "agents" / agent_id / "skills" / skill_name


def _cache_dir_for_url(agent_id: str, base_url: str, loader: URLSkillLoader) -> Path:
    """Resolve the cache dir for a URL by reading the cached manifest first.

    Used by :meth:`URLSkillLoader.refresh` to find the cache dir without
    re-fetching the manifest. Falls back to fetching the manifest if the
    cache doesn't exist yet (in which case there's nothing to refresh
    anyway, but we want symmetric semantics).
    """
    # Read every per-agent skill cache dir and find one whose manifest URL
    # matches base_url. There are at most a handful of skills per agent, so
    # this linear scan is cheap.
    agent_skills_dir = get_tilegame_home() / "agents" / agent_id / "skills"
    if agent_skills_dir.is_dir():
        for candidate in agent_skills_dir.iterdir():
            manifest_path = candidate / _MANIFEST_FILENAME
            if not manifest_path.is_file():
                continue
            try:
                cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(cached, dict) and cached.get("_source_url") == base_url:
                return candidate

    # No cache yet — fetch the manifest so we can resolve the skill name.
    base = base_url.rstrip("/")
    manifest = loader._fetch_manifest(base)
    return _cache_dir_for(agent_id, _required_manifest_str(manifest, "name"))


def _cache_matches_version(cache_dir: Path, version: str) -> bool:
    """Return True when the cached manifest's version equals ``version``.

    Per role anti-pattern: "No semver parsing — version is a string; compare
    with ``==``".
    """
    manifest_path = cache_dir / _MANIFEST_FILENAME
    if not manifest_path.is_file():
        return False
    try:
        cached = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(cached, dict) and str(cached.get("version", "")) == version


def _is_within(child: Path, parent: Path) -> bool:
    """Return True when ``child`` is at or under ``parent``.

    Both must already be resolved (no symlink games). Used to enforce that
    manifest-declared file paths can't escape the cache dir.
    """
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _clear_stale_files(cache_dir: Path, kept: set[str]) -> None:
    """Remove cached files no longer listed in the manifest.

    Keeps the cache directory honest after a version bump that drops files
    (e.g. v1 ships ``references/rules.md``, v2 renames it to
    ``references/play.md`` — the rules.md file should disappear).
    """
    keep_paths = {cache_dir / rel for rel in kept}
    keep_paths.add(cache_dir / _MANIFEST_FILENAME)

    for path in cache_dir.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if path in keep_paths:
            continue
        try:
            path.unlink()
        except OSError:
            logger.warning("Could not remove stale skill cache file %s", path)


def _retag_as_url(skill: Skill, base_url: str) -> Skill:
    """Return a copy of ``skill`` with ``source="url"`` and ``source_url`` set."""
    from dataclasses import replace

    return replace(skill, source="url", source_url=base_url)
