"""Background loop that keeps each user's AWB case ledger current (PostgreSQL only).

A group is rebuilt once it has been quiet for ESCALATION_LEDGER_QUIET_SECONDS, or sooner when
ESCALATION_LEDGER_MAX_PENDING new messages are waiting. Rebuilds are pure code (no AI calls).
"""

from __future__ import annotations

import logging

logger = logging.getLogger("escalation_analyst.ledger")


def tick(runtime) -> list[dict]:
    from app.core.analysis.master_rows import directory

    settings = runtime.settings
    pending = runtime.ledger.pending(settings.ledger_quiet_seconds, settings.ledger_max_pending, settings.ledger_batch_groups)
    if not pending:
        return []
    mappings = directory(runtime)
    results = []
    for group_id in pending:
        if runtime.stop.is_set():
            break
        name = runtime.groups.transport_info(group_id)["name"]
        result = runtime.ledger.rebuild(group_id, name, mappings)
        if result:
            results.append(result)
    if results:
        logger.info("Ledger rebuilt %s groups (%s cases)", len(results), sum(r.get("cases", 0) for r in results))
        runtime.db.events.emit({"type": "ledger_updated", "groups": [r["group_id"] for r in results]})
    return results


def run(runtime) -> None:
    while not runtime.stop.is_set():
        try:
            tick(runtime)
        except Exception:
            logger.exception("Ledger tick failed")
        runtime.stop.wait(runtime.settings.ledger_poll_seconds)


def run_facts(runtime) -> None:
    """Rules for new messages, then AI labels; loops quickly while there is backlog."""
    while not runtime.stop.is_set():
        busy = 0
        try:
            busy += runtime.facts.rules_step()
            busy += runtime.facts.ai_step()
            if runtime.people.due():
                from app.core.analysis.master_rows import directory
                runtime.people.rebuild(directory(runtime))
        except Exception:
            logger.exception("Facts step failed")
        runtime.stop.wait(0.2 if busy else runtime.settings.ledger_poll_seconds)
