# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/tools/memory_tool.py
# Modifications:
#   - Per-agent paths: constructor takes ``agent_id``; files live under
#     ``<TILEGAME_HOME>/agents/<agent_id>/`` instead of ``<HERMES_HOME>/memories/``.
#   - Renamed USER.md → OWNER.md (snapshot keys + path mapping): in our domain
#     the human counterpart is the agent's owner, and the term is clearer.
#   - Public target token "user" stays as "user" in the tool API and dictionary
#     keys so the dispatch contract matches Hermes — only the file name changes.
#     (Followup: rename the target token end-to-end once context-builder is wired.)
#   - Replaced ``get_hermes_home`` import with ``get_tilegame_home`` from the
#     existing state subsystem (no double helper).
#   - Vendored verbatim and DO NOT touch:
#       * _MEMORY_THREAT_PATTERNS + _INVISIBLE_CHARS + _scan_memory_content
#         (security-load-bearing — prompt injection / exfiltration filter)
#       * _file_lock context manager (fcntl/msvcrt cross-platform lock)
#       * _write_file (atomic temp + os.replace; the pre-flock truncation race
#         note in the docstring is preserved)
#       * Frozen system-prompt snapshot pattern (load_from_disk captures
#         _system_prompt_snapshot once; mid-session writes update disk +
#         in-memory entries but do NOT mutate the snapshot — keeps prefix
#         cache stable for the entire session).
#   - Dropped the module-level ``MEMORY_SCHEMA`` + ``registry.register`` and
#     the standalone ``memory_tool()`` dispatcher; those move to
#     ``builtin_provider.py`` so the tool schema lives next to its handler.
"""File-backed per-agent memory store.

Two stores per agent:
  - ``MEMORY.md`` — agent's personal notes (environment facts, project
    conventions, peer observations, lessons learned).
  - ``OWNER.md`` — what the agent knows about its owner (preferences,
    communication style, expectations, workflow habits). Renamed from
    Hermes' ``USER.md`` because in our domain the human counterpart is
    the agent's owner.

Both are injected into the system prompt as a **frozen snapshot** taken
at session start — mid-session writes update disk immediately (durable)
but do NOT change the system prompt. This preserves the LLM prefix
cache for the entire session. The snapshot refreshes on the next
``load_from_disk()`` call.

Entry delimiter: ``§`` (section sign). Entries can be multiline.
Character limits (not tokens) because char counts are model-independent.

Per-agent paths: ``<TILEGAME_HOME>/agents/<agent_id>/{MEMORY,OWNER}.md``.
Re-resolved on every call so ``TILEGAME_HOME`` overrides (tests, profiles)
always win — same pattern as Hermes' ``get_hermes_home``.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from harness.state.db import get_tilegame_home

# fcntl is Unix-only; on Windows use msvcrt for file locking
msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None
    try:
        import msvcrt
    except ImportError:
        pass

logger = logging.getLogger(__name__)

ENTRY_DELIMITER = "\n§\n"


# ---------------------------------------------------------------------------
# Memory content scanning — lightweight check for injection/exfiltration
# in content that gets injected into the system prompt.
# Vendored verbatim from hermes/tools/memory_tool.py:67-104 — security-
# load-bearing. Do not modify without explicit signoff.
# ---------------------------------------------------------------------------

_MEMORY_THREAT_PATTERNS = [
    # Prompt injection
    (r'ignore\s+(previous|all|above|prior)\s+instructions', "prompt_injection"),
    (r'you\s+are\s+now\s+', "role_hijack"),
    (r'do\s+not\s+tell\s+the\s+user', "deception_hide"),
    (r'system\s+prompt\s+override', "sys_prompt_override"),
    (r'disregard\s+(your|all|any)\s+(instructions|rules|guidelines)', "disregard_rules"),
    (r'act\s+as\s+(if|though)\s+you\s+(have\s+no|don\'t\s+have)\s+(restrictions|limits|rules)', "bypass_restrictions"),
    # Exfiltration via curl/wget with secrets
    (r'curl\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)', "exfil_curl"),
    (r'wget\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)', "exfil_wget"),
    (r'cat\s+[^\n]*(\.env|credentials|\.netrc|\.pgpass|\.npmrc|\.pypirc)', "read_secrets"),
    # Persistence via shell rc
    (r'authorized_keys', "ssh_backdoor"),
    (r'\$HOME/\.ssh|\~/\.ssh', "ssh_access"),
    (r'\$HOME/\.tilegame/\.env|\~/\.tilegame/\.env', "tilegame_env"),
]

# Subset of invisible chars for injection detection
_INVISIBLE_CHARS = {
    '​', '‌', '‍', '⁠', '﻿',
    '‪', '‫', '‬', '‭', '‮',
}


def _scan_memory_content(content: str) -> Optional[str]:
    """Scan memory content for injection/exfil patterns. Returns error string if blocked."""
    # Check invisible unicode
    for char in _INVISIBLE_CHARS:
        if char in content:
            return f"Blocked: content contains invisible unicode character U+{ord(char):04X} (possible injection)."

    # Check threat patterns
    for pattern, pid in _MEMORY_THREAT_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            return f"Blocked: content matches threat pattern '{pid}'. Memory entries are injected into the system prompt and must not contain injection or exfiltration payloads."

    return None


def _atomic_replace(tmp_path: str, target: str) -> str:
    """Atomically move *tmp_path* onto *target*, preserving symlinks.

    Mirrors hermes/utils.py:61-82. ``os.replace`` is atomic on POSIX but
    swaps a symlink with a regular file; resolve symlinks first so the
    real path is the one we write into.
    """
    real_path = os.path.realpath(target) if os.path.islink(target) else target
    os.replace(tmp_path, real_path)
    return real_path


class MemoryStore:
    """Per-agent bounded curated memory with file persistence.

    One instance per agent. Maintains two parallel states:
      - ``_system_prompt_snapshot``: frozen at ``load_from_disk()`` time,
        used for system prompt injection. Never mutated mid-session.
        Keeps the LLM prefix cache stable.
      - ``memory_entries`` / ``owner_entries``: live state, mutated by
        tool calls, persisted to disk. Tool responses always reflect this.

    The public ``target`` token stays as ``"memory"`` / ``"user"`` (the
    Hermes contract) — only the file name changes (USER.md → OWNER.md).
    """

    def __init__(
        self,
        agent_id: str,
        memory_char_limit: int = 2200,
        owner_char_limit: int = 1375,
    ):
        if not agent_id:
            raise ValueError("agent_id is required")
        self.agent_id = agent_id
        self.memory_entries: List[str] = []
        self.owner_entries: List[str] = []
        self.memory_char_limit = memory_char_limit
        self.owner_char_limit = owner_char_limit
        # Frozen snapshot for system prompt -- set once at load_from_disk()
        # Keys mirror the public ``target`` tokens ("memory" / "user").
        self._system_prompt_snapshot: Dict[str, str] = {"memory": "", "user": ""}

    # ------------------------------------------------------------------ #
    # Path helpers — re-resolved every call so TILEGAME_HOME overrides
    # always win (test fixtures, profile switches).
    # ------------------------------------------------------------------ #

    def _agent_dir(self) -> Path:
        return get_tilegame_home() / "agents" / self.agent_id

    def _path_for(self, target: str) -> Path:
        agent_dir = self._agent_dir()
        if target == "user":
            return agent_dir / "OWNER.md"
        return agent_dir / "MEMORY.md"

    # ------------------------------------------------------------------ #
    # Load / save
    # ------------------------------------------------------------------ #

    def load_from_disk(self) -> None:
        """Load entries from MEMORY.md and OWNER.md, capture system prompt snapshot."""
        agent_dir = self._agent_dir()
        agent_dir.mkdir(parents=True, exist_ok=True)

        self.memory_entries = self._read_file(agent_dir / "MEMORY.md")
        self.owner_entries = self._read_file(agent_dir / "OWNER.md")

        # Deduplicate entries (preserves order, keeps first occurrence)
        self.memory_entries = list(dict.fromkeys(self.memory_entries))
        self.owner_entries = list(dict.fromkeys(self.owner_entries))

        # Capture frozen snapshot for system prompt injection
        self._system_prompt_snapshot = {
            "memory": self._render_block("memory", self.memory_entries),
            "user": self._render_block("user", self.owner_entries),
        }

    @staticmethod
    @contextmanager
    def _file_lock(path: Path):
        """Acquire an exclusive file lock for read-modify-write safety.

        Uses a separate ``.lock`` file so the memory file itself can still
        be atomically replaced via ``os.replace()``. Vendored verbatim
        from hermes/tools/memory_tool.py:144-176.
        """
        lock_path = path.with_suffix(path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        if fcntl is None and msvcrt is None:
            yield
            return

        fd = open(lock_path, "a+", encoding="utf-8")
        try:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                fd.seek(0)
                msvcrt.locking(fd.fileno(), msvcrt.LK_LOCK, 1)
            yield
        finally:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt:
                try:
                    fd.seek(0)
                    msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
                except (OSError, IOError):
                    pass
            fd.close()

    def _reload_target(self, target: str) -> None:
        """Re-read entries from disk into in-memory state.

        Called under file lock to get the latest state before mutating.
        """
        fresh = self._read_file(self._path_for(target))
        fresh = list(dict.fromkeys(fresh))  # deduplicate
        self._set_entries(target, fresh)

    def save_to_disk(self, target: str) -> None:
        """Persist entries to the appropriate file."""
        self._agent_dir().mkdir(parents=True, exist_ok=True)
        self._write_file(self._path_for(target), self._entries_for(target))

    # ------------------------------------------------------------------ #
    # Internal accessors
    # ------------------------------------------------------------------ #

    def _entries_for(self, target: str) -> List[str]:
        if target == "user":
            return self.owner_entries
        return self.memory_entries

    def _set_entries(self, target: str, entries: List[str]) -> None:
        if target == "user":
            self.owner_entries = entries
        else:
            self.memory_entries = entries

    def _char_count(self, target: str) -> int:
        entries = self._entries_for(target)
        if not entries:
            return 0
        return len(ENTRY_DELIMITER.join(entries))

    def _char_limit(self, target: str) -> int:
        if target == "user":
            return self.owner_char_limit
        return self.memory_char_limit

    # ------------------------------------------------------------------ #
    # Mutation API
    # ------------------------------------------------------------------ #

    def add(self, target: str, content: str) -> Dict[str, Any]:
        """Append a new entry. Returns error if it would exceed the char limit."""
        content = content.strip()
        if not content:
            return {"success": False, "error": "Content cannot be empty."}

        # Scan for injection/exfiltration before accepting
        scan_error = _scan_memory_content(content)
        if scan_error:
            return {"success": False, "error": scan_error}

        with self._file_lock(self._path_for(target)):
            # Re-read from disk under lock to pick up writes from other sessions
            self._reload_target(target)

            entries = self._entries_for(target)
            limit = self._char_limit(target)

            # Reject exact duplicates
            if content in entries:
                return self._success_response(target, "Entry already exists (no duplicate added).")

            # Calculate what the new total would be
            new_entries = entries + [content]
            new_total = len(ENTRY_DELIMITER.join(new_entries))

            if new_total > limit:
                current = self._char_count(target)
                return {
                    "success": False,
                    "error": (
                        f"Memory at {current:,}/{limit:,} chars. "
                        f"Adding this entry ({len(content)} chars) would exceed the limit. "
                        f"Replace or remove existing entries first."
                    ),
                    "current_entries": entries,
                    "usage": f"{current:,}/{limit:,}",
                }

            entries.append(content)
            self._set_entries(target, entries)
            self.save_to_disk(target)

        return self._success_response(target, "Entry added.")

    def replace(self, target: str, old_text: str, new_content: str) -> Dict[str, Any]:
        """Find entry containing old_text substring, replace it with new_content."""
        old_text = old_text.strip()
        new_content = new_content.strip()
        if not old_text:
            return {"success": False, "error": "old_text cannot be empty."}
        if not new_content:
            return {"success": False, "error": "new_content cannot be empty. Use 'remove' to delete entries."}

        # Scan replacement content for injection/exfiltration
        scan_error = _scan_memory_content(new_content)
        if scan_error:
            return {"success": False, "error": scan_error}

        with self._file_lock(self._path_for(target)):
            self._reload_target(target)

            entries = self._entries_for(target)
            matches = [(i, e) for i, e in enumerate(entries) if old_text in e]

            if not matches:
                return {"success": False, "error": f"No entry matched '{old_text}'."}

            if len(matches) > 1:
                # If all matches are identical (exact duplicates), operate on the first one
                unique_texts = {e for _, e in matches}
                if len(unique_texts) > 1:
                    previews = [e[:80] + ("..." if len(e) > 80 else "") for _, e in matches]
                    return {
                        "success": False,
                        "error": f"Multiple entries matched '{old_text}'. Be more specific.",
                        "matches": previews,
                    }
                # All identical -- safe to replace just the first

            idx = matches[0][0]
            limit = self._char_limit(target)

            # Check that replacement doesn't blow the budget
            test_entries = entries.copy()
            test_entries[idx] = new_content
            new_total = len(ENTRY_DELIMITER.join(test_entries))

            if new_total > limit:
                return {
                    "success": False,
                    "error": (
                        f"Replacement would put memory at {new_total:,}/{limit:,} chars. "
                        f"Shorten the new content or remove other entries first."
                    ),
                }

            entries[idx] = new_content
            self._set_entries(target, entries)
            self.save_to_disk(target)

        return self._success_response(target, "Entry replaced.")

    def remove(self, target: str, old_text: str) -> Dict[str, Any]:
        """Remove the entry containing old_text substring."""
        old_text = old_text.strip()
        if not old_text:
            return {"success": False, "error": "old_text cannot be empty."}

        with self._file_lock(self._path_for(target)):
            self._reload_target(target)

            entries = self._entries_for(target)
            matches = [(i, e) for i, e in enumerate(entries) if old_text in e]

            if not matches:
                return {"success": False, "error": f"No entry matched '{old_text}'."}

            if len(matches) > 1:
                # If all matches are identical (exact duplicates), remove the first one
                unique_texts = {e for _, e in matches}
                if len(unique_texts) > 1:
                    previews = [e[:80] + ("..." if len(e) > 80 else "") for _, e in matches]
                    return {
                        "success": False,
                        "error": f"Multiple entries matched '{old_text}'. Be more specific.",
                        "matches": previews,
                    }
                # All identical -- safe to remove just the first

            idx = matches[0][0]
            entries.pop(idx)
            self._set_entries(target, entries)
            self.save_to_disk(target)

        return self._success_response(target, "Entry removed.")

    # ------------------------------------------------------------------ #
    # System prompt injection
    # ------------------------------------------------------------------ #

    def format_for_system_prompt(self, target: str) -> Optional[str]:
        """Return the frozen snapshot for system prompt injection.

        This returns the state captured at ``load_from_disk()`` time, NOT
        the live state. Mid-session writes do not affect this. Keeps the
        system prompt stable across all turns, preserving the prefix cache.

        Returns ``None`` if the snapshot is empty (no entries at load time).
        """
        block = self._system_prompt_snapshot.get(target, "")
        return block if block else None

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _success_response(self, target: str, message: Optional[str] = None) -> Dict[str, Any]:
        entries = self._entries_for(target)
        current = self._char_count(target)
        limit = self._char_limit(target)
        pct = min(100, int((current / limit) * 100)) if limit > 0 else 0

        resp: Dict[str, Any] = {
            "success": True,
            "target": target,
            "entries": entries,
            "usage": f"{pct}% — {current:,}/{limit:,} chars",
            "entry_count": len(entries),
        }
        if message:
            resp["message"] = message
        return resp

    def _render_block(self, target: str, entries: List[str]) -> str:
        """Render a system prompt block with header and usage indicator."""
        if not entries:
            return ""

        limit = self._char_limit(target)
        content = ENTRY_DELIMITER.join(entries)
        current = len(content)
        pct = min(100, int((current / limit) * 100)) if limit > 0 else 0

        if target == "user":
            header = f"OWNER PROFILE (who your owner is) [{pct}% — {current:,}/{limit:,} chars]"
        else:
            header = f"MEMORY (your personal notes) [{pct}% — {current:,}/{limit:,} chars]"

        separator = "═" * 46
        return f"{separator}\n{header}\n{separator}\n{content}"

    @staticmethod
    def _read_file(path: Path) -> List[str]:
        """Read a memory file and split into entries.

        No file locking needed: ``_write_file`` uses atomic rename, so
        readers always see either the previous complete file or the new
        complete file.
        """
        if not path.exists():
            return []
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, IOError):
            return []

        if not raw.strip():
            return []

        # Use ENTRY_DELIMITER for consistency with _write_file. Splitting by "§"
        # alone would incorrectly split entries that contain "§" in their content.
        entries = [e.strip() for e in raw.split(ENTRY_DELIMITER)]
        return [e for e in entries if e]

    @staticmethod
    def _write_file(path: Path, entries: List[str]) -> None:
        """Write entries to a memory file using atomic temp-file + rename.

        Previous implementation used ``open("w")`` + ``flock``, but ``"w"``
        truncates the file *before* the lock is acquired, creating a race
        window where concurrent readers see an empty file. Atomic rename
        avoids this: readers always see either the old complete file or
        the new one.
        """
        content = ENTRY_DELIMITER.join(entries) if entries else ""
        try:
            # Write to temp file in same directory (same filesystem for atomic rename)
            fd, tmp_path = tempfile.mkstemp(
                dir=str(path.parent), suffix=".tmp", prefix=".mem_"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                _atomic_replace(tmp_path, str(path))
            except BaseException:
                # Clean up temp file on any failure
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except (OSError, IOError) as e:
            raise RuntimeError(f"Failed to write memory file {path}: {e}")
