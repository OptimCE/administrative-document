"""What the worker must audit in the core, kept with the change it describes.

``audit_log`` is the core's: written after the local commit, a crash between
the two commits lost the line for good (the event is acknowledged as a
duplicate when it comes back). So the line is staged HERE, in the transaction
of the change (``stage``), then written to the core and cleared (``flush``):
after every core event, whether or not it staged one, when the worker starts,
and by the daily job. A line a short outage kept goes with the next event.

Staged this way: a deferral carried through a correction, or lost
(``worker.core_events``). The annexe's other audits are written after their
commit, as they were.

Written once whatever happens in between: each line has a key of its own, and
the core's ``audit_log.idempotency_key`` ignores one it already holds (a crash
between the core's commit and the clearing).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple, Protocol

import asyncpg
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.audit_log import AUDIT_LOG_DEFAULT_SOURCE
from core.audit_log.actions import AuditAction, AuditActions
from shared.models.local_models import AuditOutboxModel

logger = logging.getLogger(__name__)

_BATCH = 100

# The predicate names the core's partial unique index; without it Postgres
# finds no arbiter.
_INSERT = text(
    "INSERT INTO audit_log "
    " (id_community, timestamp, action, source, entity_type, entity_id, payload, idempotency_key) "
    "VALUES (:id_community, :occurred_at, :action, :source, :entity_type, :entity_id, "
    "        CAST(:payload AS jsonb), :key) "
    "ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING"
)


# The core's only foreign key on the table: the line's community.
_COMMUNITY_KEY = "audit_log_id_community_fkey"


class Flushed(NamedTuple):
    """The lines a flush took out of the outbox."""

    written: int = 0  # in the core, now or already
    gone: int = 0  # of a community the core no longer has
    refused: int = 0  # by any other constraint: logged whole, and lost


def key_of(event_id: uuid.UUID, action: str, change_id: int) -> str:
    """At most 119 characters for the core's 128: one line per event, action
    and change."""
    return f"{AUDIT_LOG_DEFAULT_SOURCE}:{event_id}:{action}:{change_id}"


def stage(
    local: AsyncSession,
    *,
    id_community: int,
    key: str,
    action: AuditAction,
    entity_type: str,
    entity_id: str,
    payload: Mapping[str, Any],
) -> None:
    """Add the line to the caller's transaction: it is audited if, and only if,
    that one commits."""
    local.add(
        AuditOutboxModel(
            id_community=id_community,
            idempotency_key=key,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            payload_json=dict(payload),
        )
    )


class Note(Protocol):
    """What filing reports (``engine.filing.FilingNote``)."""

    @property
    def action(self) -> str: ...

    @property
    def id_dossier(self) -> int: ...

    @property
    def payload(self) -> Mapping[str, Any]: ...


# What filing reports, as the audit names it.
NOTE_ACTIONS: dict[str, AuditAction] = {
    "deferral_carried": AuditActions.CHANGE_DEFERRAL_CARRIED,
    "deferral_lost": AuditActions.CHANGE_DEFERRAL_LOST,
}


def stage_notes(
    local: AsyncSession, *, id_community: int, event_id: uuid.UUID, notes: Iterable[Note]
) -> None:
    """One audit line per note of the event ``event_id`` filed, on the
    procedure the change is in, in the caller's transaction."""
    for note in notes:
        action = NOTE_ACTIONS.get(note.action)
        if action is None:
            continue
        stage(
            local,
            id_community=id_community,
            key=key_of(event_id, action, note.payload["change"]),
            action=action,
            entity_type="dossier",
            entity_id=str(note.id_dossier),
            payload={**note.payload, "event_id": str(event_id)},
        )


async def flush(local: AsyncSession, crm: AsyncSession) -> Flushed:
    """Write every line still waiting, of every community, the oldest first;
    commits both databases, the core first. Never raises: what could not be
    written waits for the next flush, which is soon (one log line each time).

    A line another process is writing is skipped (``SKIP LOCKED``)."""
    counts: Counter[str] = Counter()
    try:
        while True:
            lines = list(
                await local.scalars(
                    select(AuditOutboxModel)
                    .order_by(AuditOutboxModel.id)
                    .limit(_BATCH)
                    .with_for_update(skip_locked=True)
                )
            )
            if not lines:
                await local.commit()
                break
            fates = Counter([await _write(crm, line) for line in lines])
            done = [line.id for line in lines]
            await crm.commit()
            await local.execute(delete(AuditOutboxModel).where(AuditOutboxModel.id.in_(done)))
            await local.commit()
            counts += fates
    except Exception as exc:
        logger.warning("audit lines kept for the next flush: %r", exc)
        await crm.rollback()
        await local.rollback()
    return Flushed(**counts)


async def _write(crm: AsyncSession, line: AuditOutboxModel) -> str:
    """What becomes of the line, a field of ``Flushed``. One the core refuses
    is not kept: tried first at every flush, it would block the others."""
    try:
        async with crm.begin_nested():
            await crm.execute(
                _INSERT,
                {
                    "id_community": line.id_community,
                    "occurred_at": line.occurred_at,
                    "action": line.action,
                    "source": AUDIT_LOG_DEFAULT_SOURCE,
                    "entity_type": line.entity_type,
                    "entity_id": line.entity_id,
                    "payload": json.dumps(line.payload_json),
                    "key": line.idempotency_key,
                },
            )
    except IntegrityError as exc:
        cause = getattr(exc.orig, "__cause__", None)
        if (
            isinstance(cause, asyncpg.ForeignKeyViolationError)
            and cause.constraint_name == _COMMUNITY_KEY
        ):
            return "gone"  # and its audit with it (ON DELETE CASCADE)
        logger.error(
            "audit line %s refused by the core (%s) and dropped: "
            "community %s, %s on %s %s at %s, %s",
            line.idempotency_key,
            cause or exc.orig,
            line.id_community,
            line.action,
            line.entity_type,
            line.entity_id,
            line.occurred_at.isoformat(),
            json.dumps(line.payload_json),
        )
        return "refused"
    return "written"
