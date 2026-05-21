# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py
# Modifications:
#   - One unified ``Skill`` dataclass — Hermes carries skill metadata in ad-hoc
#     dicts (returned by ``tools/skills_tool.skill_view`` and consumed by
#     ``agent/skill_commands._build_skill_message``); the harness collapses that
#     into a frozen dataclass because the consumer (PromptBuilder) treats the
#     skill as an immutable bundle, not a mutable session blob.
#   - Drops every Hermes-specific field that's tied to its CLI plumbing:
#     ``platforms`` (we don't gate on OS in v1), ``metadata.hermes.config``
#     (no config.yaml-driven skill config in v1), ``setup_note`` / ``setup_skipped``
#     / ``gateway_setup_hint`` (no setup phase for game-published skills),
#     ``linked_files`` (we load references eagerly, no separate manifest), and
#     ``raw_content`` (we keep frontmatter parsed; no caller needs the raw bytes).
#   - Adds ``scope`` ("per_agent" | "shared_world") and ``source``
#     ("filesystem" | "url" with optional URL string) — both are harness-only
#     concepts (per-agent isolation per ADR-004 spirit, URL-published-by-game per
#     ADR-001). v1 only uses ``per_agent``; ``shared_world`` is forward-compat for
#     the v2 world-extension feature.
"""Skill data model.

A skill is a markdown bundle that teaches the agent how to do a thing. In our
domain the game server publishes a skill at an HTTP URL; the agent fetches it
once at session start, the bundle is parsed into a :class:`Skill`, and the
:class:`PromptBuilder` injects the ``content`` body into the system prompt.

Shape (per the skill-builder role definition):

  - ``name`` — slug identifier (e.g. ``tilegame-strategy``).
  - ``version`` — free-form string; cache invalidation key. We **do not** parse
    semver — equality is the only comparison (per role anti-pattern: "no
    semver parsing").
  - ``description`` — short summary; not currently rendered in the prompt but
    useful for logs and future skill-picker UX.
  - ``content`` — the markdown body of ``SKILL.md``, with frontmatter stripped.
    This is what the prompt builder drops verbatim into the ``## Skills``
    section.
  - ``frontmatter`` — parsed YAML frontmatter as a dict; rarely consumed
    directly but exposed for forward-compat (skill-picker UI, future condition
    filters).
  - ``references`` — name → content mapping for each ``references/*.md`` file
    that was bundled with the skill. Loaded eagerly (Hermes lazy-loads via
    ``skill_view(file_path=...)``; we don't need that complexity in v1 because
    skills are small and per-game).
  - ``scope`` — ``per_agent`` (the only v1 usage) or ``shared_world``
    (forward-compat for v2 world extension).
  - ``source`` — ``filesystem`` or ``url``. When ``url``, ``source_url`` holds
    the manifest URL (for refresh + cache invalidation).

The dataclass is frozen because a loaded skill is immutable for the rest of
the session — refresh produces a new :class:`Skill` and the registry swaps
the reference atomically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Skill:
    """One loaded skill bundle.

    Frozen — mutate by constructing a new instance and replacing the
    registry entry (see :meth:`SkillRegistry.refresh`).
    """

    name: str
    version: str
    description: str
    content: str
    frontmatter: dict[str, Any] = field(default_factory=dict)
    references: dict[str, str] = field(default_factory=dict)
    scope: str = "per_agent"
    source: str = "filesystem"
    source_url: str | None = None
