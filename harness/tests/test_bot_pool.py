"""Tests for the per-platform bot pool (harness.gateway.bot_pool).

Coverage:
- Empty pool: allocate raises BotPoolExhausted; lookups return empty.
- allocate: marks the first free entry as taken; idempotent for the
  same agent_id (returns the same entry without burning a fresh bot).
- allocate concurrency: 50 threads racing on a 10-slot pool produce
  exactly 10 winners and 40 BotPoolExhausted — no double-allocation.
- release: clears every entry the agent held; returns False when
  there's nothing to release.
- list_assigned / list_unassigned: correct partition.
- add_bot: appends a new (unassigned) entry.
- File lock + atomic_replace: many concurrent writes survive without
  torn yaml.
- Discord entries preserve ``application_id``; Telegram entries don't
  emit a stray ``application_id: null`` line.
- Missing pool file: constructor creates an empty pool yaml (so the
  rest of the API works without special-casing absence).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
import yaml

from harness.gateway.bot_pool import (
    BotEntry,
    BotPool,
    BotPoolExhausted,
)
from harness.gateway.config import Platform


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def telegram_pool_path(tmp_path: Path) -> Path:
    return tmp_path / "telegram.yaml"


@pytest.fixture
def discord_pool_path(tmp_path: Path) -> Path:
    return tmp_path / "discord.yaml"


def _populated_pool(path: Path, platform: Platform, n: int = 3) -> BotPool:
    """Build a pool with ``n`` unassigned bots and return the loaded BotPool."""
    pool = BotPool(platform, path=path)
    for i in range(n):
        pool.add_bot(
            token=f"tok-{platform.value}-{i:03d}",
            username=f"tilegame_{platform.value}_{i:03d}_bot",
            application_id=(f"app-{i:03d}" if platform == Platform.DISCORD else None),
        )
    return pool


# --------------------------------------------------------------------------- #
# Construction + empty pool
# --------------------------------------------------------------------------- #


def test_constructor_creates_empty_pool_when_file_missing(telegram_pool_path):
    assert not telegram_pool_path.exists()
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    assert telegram_pool_path.exists()
    assert pool.list_entries() == []
    assert pool.list_unassigned() == []
    assert pool.list_assigned() == []


def test_constructor_does_not_clobber_existing_file(telegram_pool_path):
    telegram_pool_path.write_text(
        "bots:\n  - token: tok\n    username: u\n", encoding="utf-8"
    )
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    assert len(pool.list_entries()) == 1


def test_default_path_under_tilegame_home(monkeypatch, tmp_path):
    """Constructor without a path uses ``$TILEGAME_HOME/bot_pool/<platform>.yaml``."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool = BotPool(Platform.TELEGRAM)
    expected = tmp_path / "bot_pool" / "telegram.yaml"
    assert pool.path == expected
    assert expected.exists()


def test_allocate_on_empty_pool_raises_exhausted(telegram_pool_path):
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    with pytest.raises(BotPoolExhausted):
        pool.allocate("sue_alex")


def test_allocate_rejects_empty_agent_id(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=1)
    with pytest.raises(ValueError):
        pool.allocate("")


# --------------------------------------------------------------------------- #
# allocate
# --------------------------------------------------------------------------- #


def test_allocate_marks_entry_as_taken_and_returns_entry(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=2)
    got = pool.allocate("sue_alex")
    assert got.assigned_to == "sue_alex"
    assert got.token == "tok-telegram-000"
    assert got.username == "tilegame_telegram_000_bot"
    # And the pool reflects the change on the next read.
    assigned = pool.list_assigned()
    assert len(assigned) == 1
    assert assigned[0].assigned_to == "sue_alex"
    assert len(pool.list_unassigned()) == 1


def test_allocate_picks_the_first_free_entry_in_order(telegram_pool_path):
    """When the first slot is already taken, allocate picks the next one."""
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=3)
    pool.allocate("agent-1")
    got = pool.allocate("agent-2")
    assert got.token == "tok-telegram-001"  # second slot
    assert pool.lookup_for_agent("agent-2").username == "tilegame_telegram_001_bot"


def test_allocate_is_idempotent_for_same_agent(telegram_pool_path):
    """Calling allocate twice for the same agent returns the same entry."""
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=3)
    a = pool.allocate("sue_alex")
    b = pool.allocate("sue_alex")
    assert a == b
    # And only one bot was consumed.
    assert len(pool.list_assigned()) == 1


def test_allocate_exhausts_pool_after_all_slots_taken(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=2)
    pool.allocate("a")
    pool.allocate("b")
    with pytest.raises(BotPoolExhausted):
        pool.allocate("c")


# --------------------------------------------------------------------------- #
# allocate atomicity under contention
# --------------------------------------------------------------------------- #


def test_allocate_atomic_under_50_concurrent_threads(telegram_pool_path):
    """50 threads race for 10 slots — exactly 10 succeed, 40 raise Exhausted.

    Critical: no two callers may walk away with the same bot. The file
    lock around read+write inside ``allocate`` is the load-bearing
    primitive — if it's wrong, multiple threads see the same "free"
    row simultaneously and clobber each other's writes.
    """
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=10)

    results: list[BotEntry] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def race(idx: int) -> None:
        try:
            entry = pool.allocate(f"agent-{idx:02d}")
            with lock:
                results.append(entry)
        except BotPoolExhausted as exc:
            with lock:
                errors.append(exc)

    barrier = threading.Barrier(50)

    def runner(idx: int) -> None:
        barrier.wait()
        race(idx)

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 10
    assert len(errors) == 40

    # Every winning bot is distinct (no double-allocate).
    winning_tokens = [r.token for r in results]
    assert len(set(winning_tokens)) == 10
    # Every winning agent is distinct (no over-write).
    winning_agents = [r.assigned_to for r in results]
    assert len(set(winning_agents)) == 10

    # The final pool yaml reflects 10 assigned + 0 free.
    final = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    assert len(final.list_assigned()) == 10
    assert len(final.list_unassigned()) == 0


def test_atomic_writes_no_torn_files_under_contention(telegram_pool_path):
    """Many add_bot writes run in parallel; the yaml never goes corrupt.

    Smoke test for the ``tempfile + os.rename`` pattern from
    ``harness/memory/store.py``. We hammer ``add_bot`` from many threads,
    then re-read the file — if any write was torn (partial-truncated)
    the yaml parser would raise.
    """
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)

    def add_one(idx: int) -> None:
        pool.add_bot(
            token=f"tok-{idx:04d}",
            username=f"bot_{idx:04d}",
        )

    threads = [threading.Thread(target=add_one, args=(i,)) for i in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # File parses cleanly — no torn writes.
    final = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    entries = final.list_entries()
    assert len(entries) == 30
    # Tokens are all distinct → no entry was lost or duplicated.
    assert len({e.token for e in entries}) == 30


# --------------------------------------------------------------------------- #
# release / lookup_for_agent
# --------------------------------------------------------------------------- #


def test_release_frees_entry_and_lookup_returns_none(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=2)
    pool.allocate("sue_alex")
    assert pool.lookup_for_agent("sue_alex") is not None
    changed = pool.release("sue_alex")
    assert changed is True
    assert pool.lookup_for_agent("sue_alex") is None
    assert len(pool.list_unassigned()) == 2
    assert len(pool.list_assigned()) == 0


def test_release_returns_false_when_agent_has_no_bots(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=2)
    pool.allocate("sue_alex")
    assert pool.release("nobody") is False
    # And sue_alex still has hers.
    assert pool.lookup_for_agent("sue_alex") is not None


def test_release_with_empty_agent_id_no_op(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=1)
    pool.allocate("sue_alex")
    assert pool.release("") is False
    assert pool.lookup_for_agent("sue_alex") is not None


def test_released_bot_is_reallocatable(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=1)
    a = pool.allocate("sue_alex")
    pool.release("sue_alex")
    b = pool.allocate("dan")
    # Same physical bot, now bound to dan.
    assert a.token == b.token
    assert b.assigned_to == "dan"


# --------------------------------------------------------------------------- #
# list_assigned / list_unassigned partition
# --------------------------------------------------------------------------- #


def test_list_partition_correct(telegram_pool_path):
    pool = _populated_pool(telegram_pool_path, Platform.TELEGRAM, n=4)
    pool.allocate("a")
    pool.allocate("b")
    assigned = pool.list_assigned()
    unassigned = pool.list_unassigned()
    assert len(assigned) == 2
    assert len(unassigned) == 2
    # Together they cover every entry; no overlap.
    all_tokens = {e.token for e in assigned} | {e.token for e in unassigned}
    assert len(all_tokens) == 4
    assert {e.assigned_to for e in assigned} == {"a", "b"}
    assert all(e.assigned_to is None for e in unassigned)


# --------------------------------------------------------------------------- #
# add_bot
# --------------------------------------------------------------------------- #


def test_add_bot_appends_unassigned_entry(telegram_pool_path):
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    entry = pool.add_bot(token="tok-new", username="newbot")
    assert entry.assigned_to is None
    assert entry.token == "tok-new"
    assert pool.list_entries() == [entry]


def test_add_bot_rejects_empty_token_or_username(telegram_pool_path):
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    with pytest.raises(ValueError):
        pool.add_bot(token="", username="u")
    with pytest.raises(ValueError):
        pool.add_bot(token="tok", username="")


def test_discord_entries_carry_application_id(discord_pool_path):
    pool = BotPool(Platform.DISCORD, path=discord_pool_path)
    pool.add_bot(token="tok", username="bot", application_id="app-1")
    entries = pool.list_entries()
    assert len(entries) == 1
    assert entries[0].application_id == "app-1"
    # YAML round-trip retains the field.
    raw = yaml.safe_load(discord_pool_path.read_text(encoding="utf-8"))
    assert raw["bots"][0]["application_id"] == "app-1"


def test_telegram_entries_omit_null_application_id_in_yaml(telegram_pool_path):
    """Cosmetic: a Telegram entry serializes without ``application_id: null``."""
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    pool.add_bot(token="tok", username="bot")
    raw = yaml.safe_load(telegram_pool_path.read_text(encoding="utf-8"))
    assert raw["bots"][0].get("application_id") is None
    # And the literal yaml text doesn't include the key.
    body = telegram_pool_path.read_text(encoding="utf-8")
    assert "application_id" not in body


# --------------------------------------------------------------------------- #
# Round trips and malformed input tolerance
# --------------------------------------------------------------------------- #


def test_reload_picks_up_external_edits(telegram_pool_path):
    """Two pool instances pointed at the same file see each other's writes."""
    a = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    a.add_bot(token="tok", username="bot")

    b = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    assert len(b.list_entries()) == 1
    b.allocate("agent-x")
    # ``a`` re-reads on every call → sees the new assignment.
    assert a.lookup_for_agent("agent-x") is not None


def test_malformed_rows_skipped(telegram_pool_path):
    """Bad rows are logged + skipped; valid rows survive."""
    telegram_pool_path.write_text(
        "\n".join(
            [
                "bots:",
                "  - token: ok-tok",
                "    username: ok",
                "  - token: ''",
                "    username: x",
                "  - 'string row'",
                "  - token: t2",
                "    username: ''",
                "  - token: t3",
                "    username: bot3",
                "",
            ]
        ),
        encoding="utf-8",
    )
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    entries = pool.list_entries()
    # Only "ok" and "bot3" are valid.
    assert {e.username for e in entries} == {"ok", "bot3"}


def test_yaml_malformed_returns_empty(telegram_pool_path):
    telegram_pool_path.write_text("not: valid: yaml: [\n", encoding="utf-8")
    pool = BotPool(Platform.TELEGRAM, path=telegram_pool_path)
    assert pool.list_entries() == []


# --------------------------------------------------------------------------- #
# Path resolution under TILEGAME_HOME override
# --------------------------------------------------------------------------- #


def test_pool_path_respects_tilegame_home_env(monkeypatch, tmp_path):
    """Switching $TILEGAME_HOME re-targets the default pool path."""
    monkeypatch.setenv("TILEGAME_HOME", str(tmp_path))
    pool = BotPool(Platform.DISCORD)
    assert pool.path == tmp_path / "bot_pool" / "discord.yaml"
    # And the directory was created lazily.
    assert (tmp_path / "bot_pool").is_dir()
