"""In-app notifications of the procedures, beyond the deadline pass (phase 4).

- ``admin_effect.applied``: a procedure went in force and its effects reached
  the CRM; to the community's managers (spec, "Prise d'effet appliquée").
- ``admin_meter.active``: a member's meter became active in an operation
  through it; to the users linked to that member, in the member portal. Sent
  when, and only when, the meter's row is written ACTIVE, with its own day:
  on the in-force write, or, for an entry dated after the effect date, by the
  daily job on that day (``meters_now_active``), once every effect of the day
  is written; once per arrival of the meter (``engine.effects.arrivals``):
  never for an entry that takes back an exit already sent (unless the meter
  had never come in), corrects the first day of a meter already there, or is
  withdrawn.
- ``admin_correspondence.recorded``: a manager recorded an answer; to the
  other managers (spec, "Réponse enregistrée").

The worker (the effect job) and the API (a step by hand, an answer) both send
them, so they live here and not in ``api/``, which the worker image does not
ship. The day's summary email tells the effects pass's procedures in force and
the answers too (``worker/digest.py``), from its own reads: nothing here feeds
it. Each function stages on the caller's ``NotificationService``: the caller
commits the CRM session, then calls ``flush_realtime``. Reads use plain
columns, never ORM objects a commit may have expired.
"""

from __future__ import annotations

import datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.notifications import (
    MANAGER_ROLES,
    Channel,
    CommunityTarget,
    NotificationCategory,
    NotificationService,
    NotificationTypes,
    UsersTarget,
)
from engine.effects import arrivals, mark_arrivals_told, row_named
from ports.crm_engine import RowKey, SqlEngineCrmRead
from shared.const import ChangeStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel, ProcedureDefinitionModel

_ADDITION = "meter_added"
_METER = 1
#: What a row reads from its first day on.
_WAS_ACTIVE = (
    int(RegulatoryStatus.ACTIVE),
    int(RegulatoryStatus.LEAVING),
    int(RegulatoryStatus.ENDED),
)


async def _procedure(local: AsyncSession, dossier_id: int) -> tuple[int, int | None, str] | None:
    row = (
        await local.execute(
            select(
                DossierModel.id_community,
                DossierModel.id_sharing_operation,
                ProcedureDefinitionModel.code,
            )
            .join(
                ProcedureDefinitionModel,
                ProcedureDefinitionModel.id == DossierModel.id_procedure_definition,
            )
            .where(DossierModel.id == dossier_id)
        )
    ).first()
    return (int(row[0]), row[1], str(row[2])) if row is not None else None


async def effect_applied(
    notify: NotificationService,
    local: AsyncSession,
    crm: AsyncSession,
    dossier_id: int,
    *,
    effective_date: datetime.date,
) -> None:
    """A procedure in force: its managers are told; each member whose meter it
    made active is told about that meter. The caller commits both sessions."""
    procedure = await _procedure(local, dossier_id)
    if procedure is None:
        return
    id_community, id_operation, code = procedure
    await notify.publish(
        type=NotificationTypes.ADMIN_EFFECT_APPLIED,
        target=CommunityTarget(community_id=id_community, roles=MANAGER_ROLES),
        category=NotificationCategory.INFORMATIONAL,
        channels=(Channel.INAPP,),
        data={
            "dossier_id": dossier_id,
            "procedure_code": code,
            "effective_date": effective_date.isoformat(),
        },
    )
    additions = await local.execute(
        select(ChangeModel.id, ChangeModel.subject_ref, ChangeModel.payload_json).where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_dossier == dossier_id,
            ChangeModel.kind == _ADDITION,
            ChangeModel.status == int(ChangeStatus.APPLIED),
        )
    )
    # An entry dated after the effect date is told by the daily job on its day.
    await _tell_members(
        notify,
        local,
        crm,
        id_community,
        id_operation,
        [
            (int(i), str(ean), dict(payload or {}))
            for i, ean, payload in additions.tuples()
            if not (payload or {}).get("late_effect")
        ],
    )


async def meters_now_active(
    notify: NotificationService,
    local: AsyncSession,
    crm: AsyncSession,
    id_community: int,
    change_ids: list[int],
) -> None:
    """Entries dated after their procedure's effect date, written active by the
    daily job on their own day, or the first day it ran since: each member is
    told then. The caller commits
    both sessions."""
    if not change_ids:
        return
    rows = await local.execute(
        select(
            ChangeModel.id,
            ChangeModel.subject_ref,
            ChangeModel.payload_json,
            ChangeModel.id_sharing_operation,
        )
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.id.in_(sorted(change_ids)),
            ChangeModel.kind == _ADDITION,
            ChangeModel.status == int(ChangeStatus.APPLIED),
        )
        .order_by(ChangeModel.id)
    )
    by_operation: dict[int | None, list[tuple[int, str, dict]]] = {}
    for change_id, ean, payload, operation in rows.tuples():
        by_operation.setdefault(operation, []).append((int(change_id), str(ean), dict(payload)))
    for operation, additions in by_operation.items():
        await _tell_members(notify, local, crm, id_community, operation, additions)


async def _tell_members(
    notify: NotificationService,
    local: AsyncSession,
    crm: AsyncSession,
    id_community: int,
    id_operation: int | None,
    additions: list[tuple[int, str, dict]],
) -> None:
    """One ``admin_meter.active`` per entry that brings its meter into the
    operation (``effects.arrivals``) and whose row the core holds active from
    that day: ACTIVE, or LEAVING or ENDED since. A stay that was over before the
    daily job first ran after its first day is told all the same, late, with
    that first day."""
    crm_read = SqlEngineCrmRead(crm)
    since_of = await arrivals(local, crm_read, id_community, [i for i, _ean, _p in additions])
    wanted: list[tuple[int, RowKey, datetime.date, object]] = []
    for change_id, ean, payload in additions:
        key = row_named(payload, _METER, ean)
        if key is not None and change_id in since_of:
            wanted.append((change_id, key, since_of[change_id], payload.get("id_member")))
    if not wanted:
        return
    rows = await crm_read.episode_rows(id_community, [key for _id, key, _since, _member in wanted])
    meters_of: dict[int, list[tuple[str, datetime.date]]] = {}
    told: dict[int, datetime.date] = {}
    for change_id, key, since, member in wanted:
        row = rows.get(key)
        if (
            row is None
            or row.regulatory_status not in _WAS_ACTIVE
            or row.valid_from != since
            or not isinstance(member, int)
        ):
            continue
        meters_of.setdefault(member, []).append((key[2], since))
        told[change_id] = since
    if not meters_of:
        return
    users_of = await _users_of_members(crm, id_community, list(meters_of))
    operation = await _operation_name(crm, id_operation)
    for member, meters in sorted(meters_of.items()):
        users = users_of.get(member)
        if not users:
            continue
        for ean, since in sorted(meters):
            await notify.publish(
                type=NotificationTypes.ADMIN_METER_ACTIVE,
                target=UsersTarget(user_ids=users, community_id=id_community),
                category=NotificationCategory.INFORMATIONAL,
                channels=(Channel.INAPP,),
                data={
                    "ean": ean,
                    "operation": operation,
                    "effective_date": since.isoformat(),
                },
            )
    await mark_arrivals_told(local, id_community, told)


async def correspondence_recorded(
    notify: NotificationService,
    *,
    id_community: int,
    dossier_id: int,
    procedure_code: str,
    response: str,
    actor: str,
) -> None:
    """An answer recorded by hand: the other managers are told."""
    await notify.publish(
        type=NotificationTypes.ADMIN_CORRESPONDENCE_RECORDED,
        target=CommunityTarget(
            community_id=id_community, roles=MANAGER_ROLES, exclude_auth_user_id=actor
        ),
        category=NotificationCategory.INFORMATIONAL,
        channels=(Channel.INAPP,),
        data={"dossier_id": dossier_id, "procedure_code": procedure_code, "response": response},
    )


async def _users_of_members(
    crm: AsyncSession, id_community: int, members: list[int]
) -> dict[int, list[int]]:
    rows = await crm.execute(
        text(
            "SELECT uml.id_member, uml.id_user FROM user_member_link uml "
            "JOIN member m ON m.id = uml.id_member "
            "WHERE m.id_community = :c AND uml.id_member = ANY(:members) "
            "ORDER BY uml.id_member, uml.id_user"
        ),
        {"c": id_community, "members": members},
    )
    users: dict[int, list[int]] = {}
    for member, user in rows.tuples():
        users.setdefault(int(member), []).append(int(user))
    return users


async def _operation_name(crm: AsyncSession, id_operation: int | None) -> str | None:
    if id_operation is None:
        return None
    name = await crm.scalar(
        text("SELECT name FROM sharing_operation WHERE id = :id"), {"id": id_operation}
    )
    return str(name) if name is not None else None
