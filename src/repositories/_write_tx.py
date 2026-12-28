# -*- coding: utf-8 -*-
"""Shared SQLite write-transaction and ORM detachment helpers for repositories."""

from __future__ import annotations

from typing import Any, Callable, TypeVar

T = TypeVar("T")


def run_repo_write(
    db: Any,
    operation_name: str,
    write_operation: Callable[[Any], T],
) -> T:
    """Run ``write_operation`` inside ``db._run_write_transaction`` with session fallback."""
    runner = getattr(db, "_run_write_transaction", None)
    if callable(runner):
        return runner(operation_name, write_operation)
    with db.get_session() as session:
        try:
            result = write_operation(session)
            session.commit()
            return result
        except Exception:
            rollback_fn = getattr(session, "rollback", None)
            if callable(rollback_fn):
                rollback_fn()
            raise


def finalize_detached_row(
    session: Any,
    row: T,
    *,
    flush: bool = True,
    refresh: bool = True,
) -> T:
    """Flush, optionally refresh, and expunge an ORM row before commit expires attributes."""
    if flush:
        flush_fn = getattr(session, "flush", None)
        if callable(flush_fn):
            flush_fn()
    if refresh:
        refresh_fn = getattr(session, "refresh", None)
        if callable(refresh_fn):
            refresh_fn(row)
    expunge_fn = getattr(session, "expunge", None)
    if callable(expunge_fn):
        expunge_fn(row)
    return row
