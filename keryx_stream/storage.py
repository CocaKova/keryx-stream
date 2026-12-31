"""Hermes conversation storage, on both sides of the v0.23.3 storage move.

Hermes v0.23.3 (NousResearch/hermes-agent#151855) removed ``hermes_state.SessionDB``. Every read
and write now goes through a store opened with ``persistence_assembly.open_persistence``. Until
v0.27.0 ``hermes_state`` keeps a stand-in that warns and carries only some of the old methods
(no ``list_prune_candidates``, no ``MAX_TITLE_LENGTH``), so this module uses the store when the
running Hermes has one and the old class only when it does not.

Both sides are imported with ``importlib``: each name exists on one Hermes version only, and
tests/test_hermes_compat.py checks plain ``from`` imports against a single Hermes tree.
"""
from __future__ import annotations

import dataclasses
import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


def _mod(name: str) -> Any | None:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def has_store() -> bool:
    """True when the running Hermes has the storage interface (v0.23.3 and later)."""
    return _mod("persistence_assembly") is not None and _mod("persistence.housekeeping.maintenance") is not None


@contextmanager
def open_store() -> Iterator[Any]:
    """This profile's store handle (shared backend, one writer per file), closed on exit."""
    pa = importlib.import_module("persistence_assembly")
    store = pa.open_persistence(pa.profile_scope())
    try:
        yield store
    finally:
        store.close()


def legacy_db() -> Any:
    """The pre-v0.23.3 ``SessionDB`` (the caller closes it)."""
    return importlib.import_module("hermes_state").SessionDB()


def get_session_row(session_id: str) -> dict[str, Any] | None:
    """The stored session row as a dict (model, billing_provider, model_config, ...), or None."""
    if has_store():
        with open_store() as store:
            record = store.sessions.get(session_id)
            return None if record is None else record.as_session_row()
    db = legacy_db()
    try:
        return db.get_session(session_id)
    finally:
        db.close()


def max_title_length(default: int = 100) -> int:
    """Hermes' session title cap."""
    mod = _mod("persistence.conversation.sessions")
    if mod is not None and hasattr(mod, "MAX_TITLE_LENGTH"):
        return int(mod.MAX_TITLE_LENGTH)
    if not has_store():
        try:
            return int(legacy_db_class().MAX_TITLE_LENGTH)
        except Exception:
            pass
    return default


def legacy_db_class() -> Any:
    return importlib.import_module("hermes_state").SessionDB


def media_root() -> str:
    """The retained media root a prune's retired attachments are checked against."""
    return str(importlib.import_module("gateway.session_ingress_media").native_inputs_root())


def prune_criteria(**fields: Any) -> Any:
    """Hermes' prune filters. One this Hermes no longer has (the cost pair, gone after v1.1.2) is
    dropped only while unset; a set one is refused, since ignoring it would prune more than asked."""
    cls = importlib.import_module("persistence.housekeeping.maintenance").PruneCriteria
    known = {f.name for f in dataclasses.fields(cls)}
    gone = sorted(k for k, v in fields.items() if k not in known and v is not None)
    if gone:
        raise ValueError(f"this Hermes cannot filter by {', '.join(gone)}")
    return cls(**{k: v for k, v in fields.items() if k in known})


def after_sessions_removed(store: Any, deleted_ids: Any, sessions_dir: Any) -> None:
    """The plugin hook, media collection and transcript-file cleanup Hermes runs after a prune."""
    importlib.import_module("session_retention").after_sessions_removed(
        store, store.scope.profile_dir, deleted_ids, reason="prune", sessions_dir=sessions_dir)
