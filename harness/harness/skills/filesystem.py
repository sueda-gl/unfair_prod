# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py
# Modifications:
#   - Single-skill ``load(skill_dir)`` instead of Hermes' walk-the-skills-tree
#     model. Hermes scans ``~/.hermes/skills/`` recursively (``iter_skill_index_files``
#     skill_utils.py:478-489) because a Hermes session has dozens of skills; the
#     harness loads exactly the skills a game's source registry points at, so
#     explicit per-skill loading is the right shape (per role anti-pattern:
#     "Don't auto-discover skills from random filesystem paths").
#   - ``parse_frontmatter`` vendored verbatim from skill_utils.py:52-86 — same
#     YAML parser, same fallback-to-key-value-split for malformed YAML.
#   - References loaded eagerly (every ``references/*.md`` file at load time).
#     Hermes lazy-loads via ``skill_view(file_path=...)`` (tools/skills_tool.py)
#     because Hermes skills can have dozens of references and only some are
#     needed per turn. Our skills are small + game-published; eager is fine.
#   - ``scripts/`` and ``templates/`` directories are intentionally ignored —
#     they're forward-compat for v2 world extension (per role anti-pattern:
#     "Don't load scripts/ or templates/ in v1").
"""Filesystem skill loader.

Reads a single skill directory matching the Hermes layout::

    <skill_dir>/
        SKILL.md            # required — YAML frontmatter + markdown body
        references/         # optional — eagerly loaded into Skill.references
            *.md
        scripts/            # ignored in v1 (v2 world-extension forward-compat)
        templates/          # ignored in v1 (v2 world-extension forward-compat)

The loader is stateless — call :meth:`load` with a skill directory, get a
:class:`Skill` back. No caching; the :class:`SkillRegistry` is the cache.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from harness.skills.types import Skill

logger = logging.getLogger(__name__)

# Vendored from /Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py:34-46
# (lazy YAML loader with CSafeLoader preference). We pay the import cost once
# at first call rather than at module import.
_yaml_load_fn = None


def _yaml_load(content: str) -> Any:
    """Parse YAML with lazy import and CSafeLoader preference."""
    global _yaml_load_fn
    if _yaml_load_fn is None:
        import yaml

        loader = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader

        def _load(value: str) -> Any:
            return yaml.load(value, Loader=loader)

        _yaml_load_fn = _load
    return _yaml_load_fn(content)


# Vendored from /Users/suedagul/hermes investigation/hermes-agent/agent/skill_utils.py:52-86
# — same regex + fallback contract. Kept verbatim because hand-rolled frontmatter
# parsing is a recurring source of subtle bugs ("---" inside a code fence,
# Windows line endings, trailing whitespace after the closing ``---``).
def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from a markdown string.

    Uses yaml with CSafeLoader for full YAML support (nested metadata, lists)
    with a fallback to simple key:value splitting for robustness.

    Returns:
        (frontmatter_dict, remaining_body)
    """
    frontmatter: dict[str, Any] = {}
    body = content

    if not content.startswith("---"):
        return frontmatter, body

    end_match = re.search(r"\n---\s*\n", content[3:])
    if not end_match:
        return frontmatter, body

    yaml_content = content[3 : end_match.start() + 3]
    body = content[end_match.end() + 3 :]

    try:
        parsed = _yaml_load(yaml_content)
        if isinstance(parsed, dict):
            frontmatter = parsed
    except Exception:
        # Fallback: simple key:value parsing for malformed YAML.
        for line in yaml_content.strip().split("\n"):
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            frontmatter[key.strip()] = value.strip()

    return frontmatter, body


class FilesystemSkillLoader:
    """Load a :class:`Skill` from a local directory.

    Stateless — instantiate once and call :meth:`load` for each skill. The
    loader does not own the on-disk path; the caller (typically the
    :class:`SkillRegistry`) passes it in.
    """

    def load(self, skill_dir: Path) -> Skill:
        """Read ``<skill_dir>/SKILL.md`` plus references and return a Skill.

        Args:
            skill_dir: Directory containing ``SKILL.md`` and optionally a
                ``references/`` subdirectory.

        Returns:
            A :class:`Skill` with ``source="filesystem"``.

        Raises:
            FileNotFoundError: If ``SKILL.md`` is missing. We fail loudly
                rather than returning an empty skill so a misconfigured
                source spec surfaces immediately.
            ValueError: If the parsed frontmatter is missing ``name`` or
                ``version`` — both are required for cache/refresh logic.
        """
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            raise FileNotFoundError(f"SKILL.md not found at {skill_md}")

        raw = skill_md.read_text(encoding="utf-8")
        frontmatter, body = parse_frontmatter(raw)

        name = _required_str(frontmatter, "name", skill_md)
        version = _required_str(frontmatter, "version", skill_md)
        description = str(frontmatter.get("description") or "").strip()
        scope = str(frontmatter.get("scope") or "per_agent").strip() or "per_agent"

        references = _load_references(skill_dir)

        return Skill(
            name=name,
            version=version,
            description=description,
            content=body.strip(),
            frontmatter=frontmatter,
            references=references,
            scope=scope,
            source="filesystem",
            source_url=None,
        )


def _required_str(frontmatter: dict[str, Any], key: str, skill_md: Path) -> str:
    """Return ``frontmatter[key]`` as a stripped str, or raise ValueError."""
    value = frontmatter.get(key)
    if value is None or not str(value).strip():
        raise ValueError(
            f"SKILL.md at {skill_md} is missing required frontmatter key '{key}'. "
            f"Add it under the leading --- block."
        )
    return str(value).strip()


def _load_references(skill_dir: Path) -> dict[str, str]:
    """Read every ``references/*.md`` file into a name → content dict.

    The key is the filename relative to the ``references/`` subdir (e.g.
    ``rules.md`` or ``moves/eating.md`` if nested). Non-``.md`` files and the
    ``scripts/`` / ``templates/`` directories are intentionally skipped — those
    are v2 world-extension forward-compat (per role anti-pattern: "Don't load
    scripts/ or templates/ in v1").
    """
    refs_dir = skill_dir / "references"
    if not refs_dir.is_dir():
        return {}

    out: dict[str, str] = {}
    for md_file in sorted(refs_dir.rglob("*.md")):
        if not md_file.is_file() or md_file.is_symlink():
            continue
        rel = md_file.relative_to(refs_dir).as_posix()
        out[rel] = md_file.read_text(encoding="utf-8")
    return out
