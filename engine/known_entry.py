"""A meter the GRD already authorises, recorded in the CRM on its past date.

A community that existed before OptimCE records its meters late. Adding one to
an operation, the manager may say that the GRD already knows it there: the
core's ``operation.meter_added`` then carries ``already_authorised`` and there
is nothing to notify, only a meter to track as active since its own day. The
same mark, with a ``correction_id``, corrects the day a meter already active
entered the operation (``previous_effective_date``: the day it was on).

``record`` answers what became of the event, or None when the ordinary filing
(``engine.routing``) decides, because a procedure still carries the meter:

- the meter is on the baseline still awaiting confirmation: already reflected,
  the confirmation covers it;
- a correction: the day of the entry in force moves, whatever procedure put it
  in force (the baseline included);
- the meter's entry or exit is under way: None, the GRD's answer is awaited;
- else an entry APPLIED at once, in a procedure of the plugin's baseline
  definition born confirmed and marked ``known_entries``. Never on the baseline
  procedure itself: the changes applied there describe its photo, older than
  any event (``routing._photo_dossiers``, ``effects._photo_record``), and an
  exit then a comeback would be misread. One such procedure per community, and
  another only for a meter already in it: one known entry of a meter each.

The entry carries the marks of a change in force on its own day (``effect_day``,
``late_effect``), so ``effects.sync`` writes the core's row ACTIVE from that day
after the caller's commit, and the daily job tries again until it did. The row
of an entry whose exit is in force too is over, and keeps the day it had.
``late_told``: no member is told that a meter active for months becomes so.
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.baseline import photographed
from engine.contracts import RegulatorPlugin
from engine.events import INVERSE, CoreEvent, DetectedChange
from engine.filing import RegionOf
from engine.lifecycle import LifecycleError, context_for, open_procedure, path_to
from engine.photo import KNOWN_DAY, recorded
from engine.steps import LIVE_STATUSES, OPEN, PHOTO_DAY, correction_of, own_day
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    EventOutcome,
    OpenedBy,
    ProcedureStatus,
)
from shared.models.local_models import ChangeModel, DossierModel, ModuleActivationModel

_ADDED = "meter_added"
_METER = int(ChangeSubjectType.METER)
_APPLIED = int(ChangeStatus.APPLIED)
_ASKED = int(ChangeStatus.PENDING)
# What the baseline says of its photo, or asks about it.
_RECORDED = (_APPLIED, _ASKED)
_MARK = "known_entries"


@dataclass(frozen=True)
class Recorded:
    outcome: EventOutcome
    change: ChangeModel | None = None


def is_known_entry(change: DetectedChange) -> bool:
    return change.kind == _ADDED and change.payload.get("already_authorised") is True


async def record(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    event: CoreEvent,
    change: DetectedChange,
    *,
    photos: Sequence[int],
    region_of: RegionOf,
) -> Recorded | None:
    """``photos``: the community's baseline procedures. Flushes, never commits."""
    moves = await _moves(local, event.id_community, change)
    since_photo = [m for m in moves if not recorded(m, photos) or m.status not in _RECORDED]
    day = _day(change.payload.get("effective_date")) or event.day
    if correction_of(change.payload) is not None:
        entry = _corrected(moves, _day(change.payload.get("previous_effective_date")))
        if entry is not None and entry.status == _ASKED:
            entry.payload_json = {
                **(entry.payload_json or {}),
                PHOTO_DAY: day.isoformat(),
                KNOWN_DAY: day.isoformat(),
            }
            await local.flush()
            return Recorded(EventOutcome.ALREADY_REFLECTED)
        if entry is not None:
            _set_day(entry, day, told_on=event.day)
            await local.flush()
            return Recorded(EventOutcome.ROUTED, entry)
    if (
        not since_photo
        and period.baseline_confirmed_at is None
        and photographed(
            period.baseline_json or {},
            _METER,
            int(change.id_sharing_operation or 0),
            change.subject_ref,
        )
    ):
        return Recorded(EventOutcome.ALREADY_REFLECTED)

    last = next(iter(since_photo or moves), None)
    if last is not None and (last.status != _APPLIED or last.kind == _ADDED):
        return None
    dossier, code = await _procedure(local, plugin, event, change, region_of=region_of)
    entry = ChangeModel(
        id_community=event.id_community,
        id_sharing_operation=change.id_sharing_operation,
        kind=change.kind,
        subject_type=int(change.subject_type),
        subject_ref=change.subject_ref,
        payload_json=dict(change.payload),
        source_event_id=event.event_id,
        procedure_code=code,
        status=_APPLIED,
        id_dossier=dossier.id,
        detected_at=event.occurred_at,
    )
    _set_day(entry, day, told_on=event.day)
    local.add(entry)
    await local.flush()
    return Recorded(EventOutcome.ROUTED, entry)


async def _moves(
    local: AsyncSession, id_community: int, change: DetectedChange
) -> list[ChangeModel]:
    """The meter's entries and exits of this operation that count, latest
    first: in force, or carried by a live procedure (a deferral only while it
    waits on an open draft)."""
    rows = await local.scalars(
        select(ChangeModel)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_sharing_operation == change.id_sharing_operation,
            ChangeModel.subject_type == int(change.subject_type),
            ChangeModel.subject_ref == change.subject_ref,
            ChangeModel.kind.in_((_ADDED, INVERSE[_ADDED])),
            or_(
                ChangeModel.status.in_(_RECORDED),
                and_(
                    ChangeModel.status == int(ChangeStatus.ATTACHED),
                    DossierModel.status.in_(LIVE_STATUSES),
                ),
                and_(
                    ChangeModel.status == int(ChangeStatus.DEFERRED),
                    DossierModel.status.in_(OPEN),
                ),
            ),
        )
        .order_by(ChangeModel.id.desc())
    )
    return list(rows)


def _corrected(moves: Sequence[ChangeModel], previous: datetime.date | None) -> ChangeModel | None:
    """The entry in force the CRM moved, or one the baseline asks about: the
    one of that day, else the latest begun by then (the baseline may hold
    another day than the CRM, or none), else the first there is."""
    entries = [m for m in moves if m.kind == _ADDED and m.status in _RECORDED]
    if not entries:
        return None
    if previous is None:
        return entries[0]
    days = [_day(own_day(e)) for e in entries]
    if previous in days:
        return entries[days.index(previous)]
    begun = [e for e, day in zip(entries, days, strict=True) if day is None or day < previous]
    return begun[0] if begun else entries[-1]


def _set_day(entry: ChangeModel, day: datetime.date, *, told_on: datetime.date) -> None:
    """``entry`` in force from ``day``, its row to write again. An entry still
    waiting for its own day, whose member the daily job is to tell, stays so."""
    payload = {k: v for k, v in (entry.payload_json or {}).items() if k != "late_written"}
    if "late_effect" not in payload:
        payload["late_told"] = told_on.isoformat()
    for key in ("effective_date", "effect_day", "late_effect"):
        payload[key] = day.isoformat()
    if PHOTO_DAY in payload:
        payload[PHOTO_DAY] = day.isoformat()
    entry.payload_json = payload


async def _procedure(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    event: CoreEvent,
    change: DetectedChange,
    *,
    region_of: RegionOf,
) -> tuple[DossierModel, str]:
    """The community's procedure of known entries this meter is not in yet,
    opened if there is none, and its definition's code."""
    baseline = plugin.catalogue().baseline(event.day)
    if baseline is None:
        raise LifecycleError(f"{plugin.code} declares no baseline procedure")
    definition = baseline.definition
    held = (
        select(ChangeModel.id)
        .where(
            ChangeModel.id_dossier == DossierModel.id,
            ChangeModel.subject_type == int(change.subject_type),
            ChangeModel.subject_ref == change.subject_ref,
        )
        .exists()
    )
    dossier = await local.scalar(
        select(DossierModel)
        .where(
            DossierModel.id_community == event.id_community,
            DossierModel.regulator == plugin.code,
            DossierModel.metadata_json.op("?")(_MARK),
            ~held,
        )
        .order_by(DossierModel.id)
        .limit(1)
    )
    if dossier is not None:
        return dossier, definition.code
    path = path_to(definition, definition.initial_step, ProcedureStatus.IN_FORCE, None)
    if not path:
        raise LifecycleError(f"{definition.code} has no way to an in-force step")
    region = region_of(plugin.code)
    if region is None:
        raise LifecycleError(f"regulator {plugin.code} has no region in regulators.json")
    dossier = await open_procedure(
        local,
        await context_for(local, plugin, definition.code, definition.version),
        id_community=event.id_community,
        id_sharing_operation=None,
        region=int(region),
        variant=None,
        opened_by=OpenedBy.SYSTEM,
        day=event.day,
        context={"reason": _MARK, "event_id": str(event.event_id)},
        step=path[-1],
    )
    dossier.metadata_json = {**(dossier.metadata_json or {}), _MARK: True}
    await local.flush()
    return dossier, definition.code


def _day(value: object) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None
