"""Large session stores must still produce per-session deltas, not permanent full refreshes.

A long-lived install holds tens of thousands of sessions. With the old fixed 10,000-row cap every
``sessions.changed`` for such a store was ``full_refresh=True`` — the Webapp/Desktop then reloaded whole
lists on a 10 s trailing throttle, so marking a chat read/unread (a one-column ``last_read_at`` change)
showed up late or only after a manual reload.
"""

from __future__ import annotations

import sqlite3

from tui_gateway import change_notice_log as cnl
from tui_gateway.change_notice_log import (
    MAX_DELTA_SESSION_IDS,
    ChangeNoticeLog,
    ProfileSessionSig,
    diff_profile_sessions,
    read_session_fingerprints,
)


def _store(path, rows: int) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, message_count INTEGER, "
        "last_read_at REAL, archived INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0, hidden INTEGER DEFAULT 0, "
        "parent_session_id TEXT, end_reason TEXT, project_id TEXT)"
    )
    conn.executemany(
        "INSERT INTO sessions(id, source, title, message_count, last_read_at) VALUES (?,?,?,?,?)",
        ((f"s{i:06d}", "desktop", f"chat {i}", 3, 100.0) for i in range(rows)),
    )
    conn.commit()
    conn.close()


def _sig(db_path, fingerprints):
    # Signatures only need to differ for the diff to consider the profile moved.
    return ProfileSessionSig(db_path=db_path, db_identity=(1, 1), sig=("revision", (1, 1), (1, 1)),
                             fingerprints=fingerprints)


def test_default_cap_covers_realistic_long_lived_stores():
    assert cnl.MAX_TRACKED_ROWS >= 100_000  # old fixed cap was 10,000
    assert cnl.MAX_TRACKED_ROWS > 28_731  # the store this regression was found on


def test_mark_read_in_a_store_over_the_old_cap_is_a_one_session_delta(tmp_path):
    db = tmp_path / "state.db"
    _store(db, 10_500)  # over the old 10,000-row cap
    before_fps = read_session_fingerprints(db)
    assert before_fps is not None and len(before_fps) == 10_500

    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET last_read_at = 0.0 WHERE id = 's007777'")  # "mark as unread"
    conn.commit()
    conn.close()

    delta = diff_profile_sessions(
        "default", _sig(db, before_fps), ProfileSessionSig(db_path=db, db_identity=(1, 1),
                                                             sig=("revision", (2, 1), (2, 1))), ChangeNoticeLog())
    assert delta is not None
    assert delta["full_refresh"] is False
    assert delta["session_ids"] == ["s007777"]
    assert delta["tree_changed"] is False


def test_many_changed_rows_still_collapse_to_a_full_refresh(tmp_path):
    db = tmp_path / "state.db"
    _store(db, 300)
    before_fps = read_session_fingerprints(db)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET title = title || '!'")  # every row moved: not attributable per id
    conn.commit()
    conn.close()
    after = ProfileSessionSig(db_path=db, db_identity=(1, 1), sig=("revision", (2, 1), (2, 1)))
    delta = diff_profile_sessions("default", _sig(db, before_fps), after, ChangeNoticeLog())
    assert 300 > MAX_DELTA_SESSION_IDS
    assert delta is not None and delta["full_refresh"] is True


def test_a_store_over_the_configured_cap_still_falls_back_to_a_full_refresh(tmp_path):
    db = tmp_path / "state.db"
    _store(db, 50)
    assert read_session_fingerprints(db, max_rows=49) is None  # over the cap: unattributable
    assert read_session_fingerprints(db, max_rows=50) is not None


def test_row_digest_is_stable_within_a_process_and_sensitive_to_every_column():
    row = ("s1", "desktop", "title", 3, 100.0, None)
    assert cnl._digest_tuple(row) == cnl._digest_tuple(tuple(row))
    for i in range(len(row)):
        changed = list(row)
        changed[i] = "x" if not isinstance(row[i], str) else row[i] + "!"
        assert cnl._digest_tuple(tuple(changed)) != cnl._digest_tuple(row)
