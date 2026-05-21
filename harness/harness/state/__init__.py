"""State layer for the tilegame-harness — SQLite-backed session and message storage."""

from harness.state.db import default_db_path, get_tilegame_home
from harness.state.migrations import SCHEMA_VERSION
from harness.state.session import (
    CLI_CHAT,
    CLI_SOURCE,
    SessionDB,
    build_session_key,
)

__all__ = [
    "CLI_CHAT",
    "CLI_SOURCE",
    "SCHEMA_VERSION",
    "SessionDB",
    "build_session_key",
    "default_db_path",
    "get_tilegame_home",
]
