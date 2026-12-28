"""What the CRM changed of the annexe's plans while the module was off.

Spec, "Réactivation". While the module is off, nothing crm-backend says of a
community is filed (``engine.routing``: ``MODULE_DISABLED``). What it said of a
step the annexe had planned is lost: an exit in a draft, sent, deferred or in
force, an entry still to come, a key for a later day. The annexe would go on
holding the step on its old day, and the GRD would learn it so.

When a period's photo is taken (a reactivation, or a baseline nobody answered
taken up), each meter's last step is read against the CRM's own records. On
another day there, or there no more, the annexe tells itself what crm-backend
would have announced had the module stayed on: the step taken back on its
day, then the step on its new day if it has one, as one correction of its own,
through the router (``engine.routing.route_event``). A draft line goes, or
moves; a sent step gets its corrective draft; a deferred one stays deferred. A
key the CRM approved for a later day that the annexe does not have is
announced too. Those meters are not asked about: the annexe knows what the GRD
was told of them.

Only the meter's last step is read, and only when the CRM's records say plainly
which stay it is of: a stay the CRM merged with another, or one it begins
before the annexe's step that came before, is left as it is. A meter the CRM no
longer has at all left on the day it was deleted, which its records took with
them: its exit is told on the day of the photo at the latest.
"""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.contracts import RegulatorPlugin
from engine.events import INVERSE, CoreEvent
from engine.filing import RegionOf
from engine.steps import LIVE_STATUSES, OPEN, Step, moves, steps_of
from ports.crm_engine import EngineCrmRead, PhotoKey
from shared import audit_outbox
from shared.const import ChangeStatus, ChangeSubjectType
from shared.models.local_models import ChangeModel, DossierModel, ModuleActivationModel

#: crm-backend's reason for a step it takes back.
TAKEN_BACK = "configuration_deleted"
#: On what the annexe told itself: the period whose photo found it.
RETOLD = "retold"

_METER = int(ChangeSubjectType.METER)
_STEPS = ("meter_added", "meter_removed")
_NAMESPACE = uuid.UUID("5f0d7a1e-3c2b-4e47-9a51-6b0e2d9c8a41")
_ONE = datetime.timedelta(days=1)


@dataclass(frozen=True)
class Unseen:
    """The annexe's last step of a meter, which the CRM has on ``day`` now
    (None: no more). ``placed``: the annexe's steps say where the meter is
    once it is told (an entry, or an exit after an entry it filed): nothing is
    left to ask of it."""

    operation: int
    ean: str
    step: Step
    day: str | None
    placed: bool


def _iso(day: datetime.date | None) -> str | None:
    return day.isoformat() if day else None


async def unseen_steps(
    local: AsyncSession,
    crm: EngineCrmRead,
    id_community: int,
    *,
    today: datetime.date,
    asked: bool = False,
) -> list[Unseen]:
    """The meters whose last step, an exit (in force or not) or an entry still
    to come, the CRM no longer has on that day. ``asked``: the meters are asked
    about again, on the photo of ``today`` (a baseline nobody answered): only a
    step still to come, which the CRM has no more or on a day still to come, is
    told; one of a day gone by, on either side, is the question's
    (``engine.photo.carry_over``), and so is what the GRD has of the meter
    today (``baseline.as_proposed``)."""
    subjects = await local.execute(
        select(ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_type == _METER,
            ChangeModel.id_sharing_operation.is_not(None),
            ChangeModel.kind.in_(_STEPS),
        )
        .distinct()
    )
    found: list[Unseen] = []
    for operation, ean in sorted((int(o), str(r)) for o, r in subjects.tuples() if o is not None):
        steps = await steps_of(local, id_community, operation, ean)
        moved = [s for s in moves([s for s in steps if s.carried]) if not s.asked]
        own = [s for s in moved if s.day]
        if not own:
            continue
        last = max(own, key=lambda s: (s.day, s.id))
        if last.kind not in _STEPS:
            continue
        if last.enters and last.change.status == int(ChangeStatus.APPLIED):
            continue  # in force: nothing was planned
        stays = await crm.stays(id_community, operation, ean)
        known, day = _crm_day(last, own, stays, today=today)
        gone_by = last.day <= str(today) or (day is not None and day <= str(today))
        if not known or day == last.day or (asked and gone_by):
            continue
        placed = last.enters or any(s.enters for s in moved if s.id != last.id)
        found.append(Unseen(operation, ean, last, day, placed))
    return found


def _crm_day(
    last: Step,
    own: Sequence[Step],
    stays: Sequence[tuple[datetime.date | None, datetime.date | None]],
    *,
    today: datetime.date,
) -> tuple[bool, str | None]:
    """(Is it plain which of the CRM's stays ``last`` is a step of?, the day the
    CRM has it on, None: no more)."""
    if last.enters:
        before = [s.day for s in own if not s.enters and s.day < last.day]
        stay = next((s for s in stays if s[1] is None or s[1].isoformat() >= last.day), None)
        if stay is None:
            return True, None
        start = _iso(stay[0])
        if start is None or (before and start <= max(before)):
            return False, None  # a stay that began before the meter left: another one
        return True, start
    if not stays:
        # Deleted from the CRM, its records with it, on a day nobody kept.
        return True, min(last.day, today.isoformat())
    entered = [s.day for s in own if s.enters and s.day < last.day]
    begun = [s for s in stays if s[0] is None or s[0].isoformat() < last.day]
    if not begun:
        return False, None
    end = begun[-1][1]
    if end is not None and entered and end.isoformat() < max(entered):
        return False, None  # it ended before the annexe's entry: another stay
    return True, _iso(end + _ONE) if end is not None else None


async def unseen_keys(
    local: AsyncSession, crm: EngineCrmRead, id_community: int, *, today: datetime.date
) -> list[PhotoKey]:
    """The keys the CRM approved for a later day that the annexe does not
    have on that day (filed, deferred, or in force)."""
    planned = await crm.keys_after(id_community, on=today)
    if not planned:
        return []
    rows = await local.execute(
        select(ChangeModel, DossierModel.status)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(ChangeModel.id_community == id_community, ChangeModel.kind == "key_changed")
    )
    held: set[tuple[int, str, str]] = set()
    for change, holder in rows.tuples():
        carried = (
            change.status == int(ChangeStatus.APPLIED)
            or (change.status == int(ChangeStatus.ATTACHED) and holder in LIVE_STATUSES)
            or (change.status == int(ChangeStatus.DEFERRED) and holder in OPEN)
        )
        payload = change.payload_json or {}
        day = str(payload.get("start_date") or payload.get("effective_date") or "")[:10]
        if carried and change.id_sharing_operation is not None:
            held.add((int(change.id_sharing_operation), str(change.subject_ref), day))
    return [
        k
        for k in planned
        if (k.id_sharing_operation, str(k.id_key), k.start_date.isoformat()) not in held
    ]


def _meter_events(
    period: ModuleActivationModel, unseen: Unseen, now: datetime.datetime
) -> list[CoreEvent]:
    """What crm-backend would have announced: the step taken back on its day,
    then on its new day, one correction."""
    correction = f"reactivation-{period.id}-{unseen.ean}"
    step = unseen.step
    said = {k: step.payload.get(k) for k in ("id_member", "grd", "injection_status")}

    def told(kind: str, day: str, reason: str, last: bool, n: int) -> CoreEvent:
        payload: dict[str, Any] = {
            "ean": unseen.ean,
            "effective_date": day,
            **said,
            "status": 1,
            "id_sharing_operation": unseen.operation,
            "reason": reason,
            "correction_id": correction,
            "correction_last": last,
            RETOLD: period.id,
        }
        return CoreEvent(
            event_id=uuid.uuid5(_NAMESPACE, f"{correction}:{n}"),
            event_type=f"operation.{kind}",
            occurred_at=now,
            id_community=period.id_community,
            aggregate_type="operation",
            aggregate_id=str(unseen.operation),
            payload=payload,
        )

    events = [told(INVERSE[step.kind], step.day, TAKEN_BACK, unseen.day is None, 0)]
    if unseen.day is not None:
        events.append(told(step.kind, unseen.day, "configuration", True, 1))
    return events


def _key_event(period: ModuleActivationModel, key: PhotoKey, now: datetime.datetime) -> CoreEvent:
    start = key.start_date.isoformat()
    return CoreEvent(
        event_id=uuid.uuid5(
            _NAMESPACE,
            f"reactivation-{period.id}-key-{key.id_sharing_operation}-{key.id_key}-{start}",
        ),
        event_type="operation.key_assigned",
        occurred_at=now,
        id_community=period.id_community,
        aggregate_type="operation",
        aggregate_id=str(key.id_sharing_operation),
        payload={
            "id_sharing_operation": key.id_sharing_operation,
            "id_key": key.id_key,
            "key_name": key.name,
            "start_date": start,
            RETOLD: period.id,
        },
    )


async def tell(
    local: AsyncSession,
    crm: EngineCrmRead,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    unseen: Sequence[Unseen],
    keys: Sequence[PhotoKey],
    *,
    now: datetime.datetime,
    region_of: RegionOf,
) -> list[int]:
    """Each filed as the router files crm-backend's events, what it reports
    audited in the same transaction (a deferral carried to the new day).
    Returns the procedures whose badges are to be brought in line."""
    from engine.routing import route_event  # the router takes the photo: imported late

    events = [e for u in unseen for e in _meter_events(period, u, now)]
    events += [_key_event(period, k, now) for k in keys]
    touched: list[int] = []
    for event in events:
        result = await route_event(
            event,
            local=local,
            crm=crm,
            registry={plugin.code: plugin},
            region_of=region_of,
            now=now,
        )
        touched += [*result.dossiers, *result.to_sync]
        audit_outbox.stage_notes(
            local, id_community=period.id_community, event_id=event.event_id, notes=result.notes
        )
    return sorted(set(touched))


def just_told(period: ModuleActivationModel, taken: Any) -> list[int]:
    """The procedures the photo of ``period`` filed of the module off, when it
    was taken since its ``baseline_json`` was ``taken``: their badges are to be
    brought in line once the caller has committed."""
    if period.baseline_json is taken:
        return []
    return [int(i) for i in (period.baseline_json or {}).get(RETOLD) or ()]
