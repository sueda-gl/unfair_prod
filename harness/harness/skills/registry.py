# Tier 4 (greenfield with no direct precedent)
# Hermes maintains an in-process LRU-cached skill index (``prompt_builder.py:858-905``
# — ``_build_skills_manifest`` + ``_load_skills_snapshot``) plus a disk snapshot at
# ``~/.hermes/.skills_prompt_snapshot.json`` keyed by mtime/size manifests, scanning
# every directory under ``~/.hermes/skills/``. We don't replicate that here because
# (a) the harness loads a small explicit set of skills per agent (per role
# anti-pattern: "Don't auto-discover skills from random filesystem paths"),
# (b) the cache is per-agent rather than global, and (c) the refresh semantics
# are webhook-driven, not mtime-driven. The result is a much smaller class.
"""Per-agent skill registry.

Tracks which skills are currently loaded for each agent and routes load /
refresh / unload calls to the appropriate loader (:class:`FilesystemSkillLoader`
or :class:`URLSkillLoader`).

A source spec is either:

- a :class:`pathlib.Path` or absolute path string → filesystem load
- a string starting with ``http://`` or ``https://`` → URL load

The registry is process-global by convention (one harness, many agents) and
thread-safe via an internal :class:`threading.RLock`. v1 agent loops are
single-threaded per agent, but the gateway in Phase 3 will dispatch to
multiple agent threads through the same registry.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import httpx

from harness.skills.filesystem import FilesystemSkillLoader
from harness.skills.types import Skill
from harness.skills.url import URLSkillLoader

logger = logging.getLogger(__name__)

SourceSpec = str | Path


class SkillRegistry:
    """Per-agent skill cache + loader dispatch.

    Construction takes optional loaders so tests can inject mocks; production
    callers use the defaults (a fresh ``FilesystemSkillLoader`` and a
    ``URLSkillLoader`` with a default ``httpx.Client``).
    """

    def __init__(
        self,
        filesystem_loader: FilesystemSkillLoader | None = None,
        url_loader: URLSkillLoader | None = None,
    ):
        self._filesystem_loader = filesystem_loader or FilesystemSkillLoader()
        self._url_loader = url_loader or URLSkillLoader()
        # agent_id → skill_name → Skill
        self._loaded: dict[str, dict[str, Skill]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def load_skill(self, agent_id: str, source: SourceSpec) -> Skill:
        """Load a skill for an agent, replacing any prior skill with the same name.

        Args:
            agent_id: The owning agent.
            source: Either a filesystem path (string or :class:`Path`) or an
                HTTP(S) URL string.

        Returns:
            The loaded :class:`Skill`.
        """
        if not agent_id:
            raise ValueError("agent_id is required")

        skill = self._load_one(agent_id, source)

        with self._lock:
            agent_skills = self._loaded.setdefault(agent_id, {})
            agent_skills[skill.name] = skill

        logger.info(
            "loaded skill: agent_id=%s name=%s version=%s source=%s",
            agent_id,
            skill.name,
            skill.version,
            skill.source,
        )
        return skill

    def refresh(self, agent_id: str, source: SourceSpec) -> Skill:
        """Re-pull a skill from its source, bypassing any cache.

        For filesystem sources this is identical to :meth:`load_skill` — the
        filesystem loader has no in-memory cache. For URL sources this drops
        the cached manifest before fetching, so version-match short-circuiting
        never fires.

        Called by the loop-builder's webhook handler when the game signals a
        skill update (per role definition: "Re-pull on webhook signal").
        """
        if not agent_id:
            raise ValueError("agent_id is required")

        if _is_url(source):
            skill = self._url_loader.refresh(agent_id, str(source))
        else:
            skill = self._filesystem_loader.load(_as_path(source))

        with self._lock:
            self._loaded.setdefault(agent_id, {})[skill.name] = skill

        logger.info(
            "refreshed skill: agent_id=%s name=%s version=%s source=%s",
            agent_id,
            skill.name,
            skill.version,
            skill.source,
        )
        return skill

    def list_loaded(self, agent_id: str) -> list[Skill]:
        """Return the currently loaded skills for ``agent_id``.

        The returned list is a snapshot — callers can iterate it without
        holding the registry lock. Sorted by skill name for deterministic
        prompt assembly (the PromptBuilder injects in list order).
        """
        with self._lock:
            agent_skills = self._loaded.get(agent_id, {})
            return [agent_skills[k] for k in sorted(agent_skills)]

    def unload_skill(self, agent_id: str, skill_name: str) -> bool:
        """Drop a single skill for an agent. Returns True if anything was removed."""
        with self._lock:
            agent_skills = self._loaded.get(agent_id)
            if not agent_skills or skill_name not in agent_skills:
                return False
            del agent_skills[skill_name]
            return True

    def clear(self, agent_id: str) -> None:
        """Drop every loaded skill for ``agent_id`` (used by tests)."""
        with self._lock:
            self._loaded.pop(agent_id, None)

    # ------------------------------------------------------------------ #
    # Internal
    # ------------------------------------------------------------------ #

    def _load_one(self, agent_id: str, source: SourceSpec) -> Skill:
        """Dispatch to the filesystem or URL loader based on ``source`` shape."""
        if _is_url(source):
            return self._url_loader.load(agent_id, str(source))
        return self._filesystem_loader.load(_as_path(source))


# ---------------------------------------------------------------------- #
# Helpers
# ---------------------------------------------------------------------- #


def _is_url(source: SourceSpec) -> bool:
    """Return True when ``source`` looks like an HTTP(S) URL."""
    if isinstance(source, Path):
        return False
    s = str(source).strip()
    return s.startswith("http://") or s.startswith("https://")


def _as_path(source: SourceSpec) -> Path:
    """Coerce a source spec into a :class:`Path` for filesystem loading."""
    if isinstance(source, Path):
        return source
    return Path(str(source)).expanduser()


# Re-export httpx here so the wiring layer can construct a shared client to
# inject into ``URLSkillLoader`` without importing httpx separately. Cheap and
# clarifies the dep.
__all__ = ["SkillRegistry", "SourceSpec", "httpx"]
