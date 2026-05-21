"""Skill subsystem — markdown bundles loaded from disk or HTTP.

Wires together:

- :class:`Skill` — frozen dataclass for one loaded skill bundle.
- :class:`FilesystemSkillLoader` — reads a ``<skill_dir>/SKILL.md`` plus
  eager ``references/*.md`` files into a :class:`Skill`.
- :class:`URLSkillLoader` — fetches ``<base_url>/skill.json`` + declared
  files into a per-agent cache, then defers to the filesystem loader.
- :class:`SkillRegistry` — per-agent in-memory registry with
  ``load_skill`` / ``refresh`` / ``list_loaded`` / ``unload_skill`` /
  ``clear`` methods. The downstream consumer is
  :class:`harness.prompt.PromptBuilder`, which calls
  :meth:`SkillRegistry.list_loaded` once per agent at session start and
  injects each :class:`Skill`'s ``content`` body into the system prompt.
"""

from harness.skills.filesystem import FilesystemSkillLoader, parse_frontmatter
from harness.skills.registry import SkillRegistry, SourceSpec
from harness.skills.types import Skill
from harness.skills.url import URLSkillLoader

__all__ = [
    "FilesystemSkillLoader",
    "Skill",
    "SkillRegistry",
    "SourceSpec",
    "URLSkillLoader",
    "parse_frontmatter",
]
