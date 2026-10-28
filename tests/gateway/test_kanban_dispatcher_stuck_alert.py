"""#116118: a stuck dispatcher must raise an actionable card, not just a log line.

Before this, ``gateway.kanban_watchers._kanban_dispatcher_watcher`` only ever
called ``logger.warning`` when the ready queue stayed non-empty with zero
spawns for several ticks — a real incident (t_bf15d604, 40h stuck in
``ready``) produced thousands of log lines and zero action. These tests cover
the two pure building blocks the watcher now uses to turn that into a kanban
card: ``_KanbanDispatcher.stuck_board_slugs`` (which board is actually stuck)
and ``escalate_dispatcher_stuck`` (file the card, once per board per hour).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

from gateway.kanban_watchers_dispatcher import (
    _KanbanDispatcher,
    _resolve_dispatcher_settings,
    escalate_dispatcher_stuck,
)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _dispatcher() -> _KanbanDispatcher:
    settings = _resolve_dispatcher_settings({}, kb)
    return _KanbanDispatcher(kb, settings)


def test_stuck_board_slugs_empty_when_nothing_ready(kanban_home):
    assert _dispatcher().stuck_board_slugs() == []


def test_stuck_board_slugs_names_board_with_spawnable_ready_task(kanban_home, monkeypatch):
    from hermes_cli import profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker-a")
        assert kb.get_task(conn, tid).status == "ready"

    assert _dispatcher().stuck_board_slugs() == ["default"]

    # Once claimed it's no longer spawnable — not stuck anymore.
    with kbc.connect() as conn:
        kb.claim_task(conn, tid)
    assert _dispatcher().stuck_board_slugs() == []


def test_escalate_dispatcher_stuck_files_a_triage_card(kanban_home):
    card_id = escalate_dispatcher_stuck(kb, "default", 12, now=10_000_000)
    assert card_id

    with kbc.connect() as conn:
        card = kb.get_task(conn, card_id)
    assert card is not None
    assert card.status == "triage"
    assert card.assignee is None
    assert "stuck" in card.title.lower()
    assert "default" in card.title


def test_escalate_dispatcher_stuck_routes_to_configured_assignee(kanban_home):
    card_id = escalate_dispatcher_stuck(
        kb, "default", 12, now=10_000_000, assignee="ops-triage",
    )
    with kbc.connect() as conn:
        card = kb.get_task(conn, card_id)
    assert card.assignee == "ops-triage"
    # Assigned cards skip the manual triage column — they're routed, not parked.
    assert card.status != "triage"


def test_escalate_dispatcher_stuck_is_idempotent_within_the_hour(kanban_home):
    """One card per board per hour bucket — a persistent stall must not spam."""
    first = escalate_dispatcher_stuck(kb, "default", 5, now=10_000_000)
    second = escalate_dispatcher_stuck(kb, "default", 40, now=10_000_500)
    assert first == second

    with kbc.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE title LIKE 'ALERT: dispatcher stuck%'"
        ).fetchone()[0]
    assert count == 1

    # A new hour bucket is a genuinely new stall window -> a new card.
    third = escalate_dispatcher_stuck(kb, "default", 50, now=10_000_000 + 3700)
    assert third != first
