"""Session prune and session lookup on Hermes v0.23.3+'s storage interface.

Run against a v0.23.3-or-later tree: HERMES_AGENT_ROOT=<tree> pytest tests/test_storage_store.py.
On an older tree (no persistence_assembly) these skip; test_panels_prune_route.py covers that side.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

HERMES_ROOT = Path(os.environ.get("HERMES_AGENT_ROOT") or Path.home() / ".hermes" / "hermes-agent")
if str(HERMES_ROOT) not in sys.path:
    sys.path.insert(0, str(HERMES_ROOT))

pytest.importorskip("persistence_assembly")

from keryx_stream import panels as ks  # noqa: E402
from keryx_stream import storage  # noqa: E402


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import persistence_assembly

    yield tmp_path
    persistence_assembly.close_all_stores()


def _seed(home: Path, sid: str, days_old: float, ended: bool = True) -> None:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import hermes_state

        db = hermes_state.SessionDB(db_path=home / "state.db")
        db.create_session(sid, "gateway")
        if ended:
            db.end_session(sid, "test")
        db.close()
    then = time.time() - days_old * 86400
    conn = sqlite3.connect(home / "state.db")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    sets = ", ".join(f"{c} = ?" for c in ("started_at", "last_active") if c in cols)
    n = sets.count("?")
    conn.execute(f"UPDATE sessions SET {sets} WHERE id = ?", (*([then] * n), sid))
    if ended and "ended_at" in cols:
        conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (then + 60, sid))
    conn.commit()
    conn.close()


def test_has_store():
    assert storage.has_store()
    assert storage.max_title_length() >= 50


def test_dry_run_then_prune(home):
    _seed(home, "ancient", 200)
    _seed(home, "recent", 10)
    _seed(home, "ancient-open", 200, ended=False)

    dry = ks.sessions_prune({"dry_run": True})
    assert dry["ok"] is True and dry["removed"] == 0
    assert [s["id"] for s in dry["sessions"]] == ["ancient"]
    assert dry["matched"] == 1

    wet = ks.sessions_prune({"older_than_days": 90})
    assert wet["ok"] is True and wet["removed"] == 1
    with storage.open_store() as store:
        assert store.sessions.get("ancient") is None
        assert store.sessions.get("recent") is not None
        assert store.sessions.get("ancient-open") is not None


def test_attribute_filter_suppresses_age_default(home):
    _seed(home, "ancient", 200)
    _seed(home, "recent", 10)
    assert ks.sessions_prune({"dry_run": True, "max_messages": 100})["matched"] == 2
    assert ks.sessions_prune({"dry_run": True, "max_messages": 100, "older_than_days": 90})["matched"] == 1


def test_a_filter_this_hermes_lacks_is_refused_not_ignored():
    assert storage.prune_criteria(title_like="x", not_a_filter=None).title_like == "x"
    with pytest.raises(ValueError, match="not_a_filter"):
        storage.prune_criteria(not_a_filter=1)


def test_session_row(home):
    _seed(home, "s1", 1)
    row = storage.get_session_row("s1")
    assert row is not None and row["id"] == "s1" and "model" in row
    assert storage.get_session_row("nope") is None
    assert ks._session_route("nope") == {}
