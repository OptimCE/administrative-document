"""Filing a core event into procedures (spec, "Moteur événements → démarches").

For each event, in the caller's transaction:

1. Idempotency: an event already in ``processed_event`` raises
   ``DuplicateEventError`` and nothing is written.
2. Activation, read from the CRM on every event: module inactive, or the event
   older than the current period, and nothing is created.
3. The event becomes a change (``engine.events``). One the core already
   reflects (a meter added that is already tracked) creates nothing. A meter
   the GRD already authorises (``already_authorised``) has nothing to notify:
   it is recorded in force on its own day (``engine.known_entry``), unless a
   procedure still carries it.
4. The community's regulator picks the plugin; its catalogue in force picks
   the procedures the change feeds (``engine.filing.placements``: a community
   change once per operation holding meters for an operation procedure, and
   an open draft that absorbs it first). No plugin, or no procedure: nothing.
5. Per target procedure: the change is recorded; if its inverse still sits in
   an open draft, deferred or not, and the change takes back that same move
   (added then removed before sending, on the same day: ``filing._undoes``),
   both are cancelled, and a system draft left empty is cancelled too.
   Otherwise it joins the open draft of that family (created if none; a READY
   one goes back to draft).
6. The draft is recomputed: variant (the plugin's), reference GRD, pieces,
   generated pieces marked stale, next action.
7. ``processed_event`` records the outcome, whatever it is.

The caller commits, then publishes the realtime hints for the procedures
returned: never before the commit.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import and_, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from domain.regions import region_for_regulator
from engine.activation import reconcile_activation
from engine.baseline import asked, ensure_baseline, photographed
from engine.contracts import REMOVAL_KINDS, PluginRegistry, RegulatorPlugin, plugin_for
from engine.events import INVERSE, CoreEvent, DetectedChange, EventError, change_of
from engine.filing import (
    FilingNote,
    RegionOf,
    announces,
    file_change,
    new_day_of_a_sent_step,
    placements,
    settle_correction,
    step_announced_again,
)
from engine.known_entry import is_known_entry, record
from engine.photo import recorded
from engine.reconcile import TAKEN_BACK, just_told
from engine.steps import (
    ANNOUNCED_FOR,
    GOES_ON_OVER,
    LEFT_THE_CRM,
    LIVE_STATUSES,
    METER_ADDITIONS,
    OPEN,
    PHOTO_DAY,
    Step,
    changed_nothing,
    correction_of,
    ends_a_correction,
    held_instead,
    in_before,
    in_operation,
    more_to_come,
    moves,
    since_photo,
    standing_before,
    steps_of,
)
from engine.tidying import tidy
from ports.crm_engine import EngineCrmRead
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    EventOutcome,
)
from shared.models.local_models import (
    ChangeModel,
    DossierModel,
    ModuleActivationModel,
    ProcessedEventModel,
)

logger = logging.getLogger(__name__)

# The changes whose subject the core tracks, and how they name it.
_TRACKED_KINDS = {
    "meter_added": ChangeSubjectType.METER,
    "installation_added": ChangeSubjectType.METER,
    "key_changed": ChangeSubjectType.KEY,
}
# A change in one of these never reached anyone, or was turned down.
_CARRY_NOTHING = (
    int(ChangeStatus.CANCELLED),
    int(ChangeStatus.EXCLUDED),
    int(ChangeStatus.REFUSED),
)


class DuplicateEventError(Exception):
    """The event was already processed. Nothing was written."""


@dataclass(frozen=True)
class RoutingResult:
    outcome: EventOutcome
    dossiers: tuple[int, ...] = ()
    changes: tuple[int, ...] = ()
    # To audit once the caller has committed (``FilingNote``).
    notes: tuple[FilingNote, ...] = ()
    # The procedures whose badges are to be brought in line in the core, after
    # that commit: none while other events of the correction follow, in this
    # operation or another it began in, all those it touched once they are filed.
    to_sync: tuple[int, ...] = ()


@dataclass
class _Filing:
    dossiers: list[int] = field(default_factory=list)
    changes: list[int] = field(default_factory=list)
    notes: list[FilingNote] = field(default_factory=list)
    corrected: list[int] = field(default_factory=list)
    # Its correction goes on: in this operation, or in another one.
    waits: bool = False
    waits_for_another: bool = False
    ends: str | None = None


async def route_event(
    event: CoreEvent,
    *,
    local: AsyncSession,
    crm: EngineCrmRead,
    registry: PluginRegistry,
    region_of: RegionOf = region_for_regulator,
    now: datetime.datetime | None = None,
) -> RoutingResult:
    if await local.get(ProcessedEventModel, event.event_id) is not None:
        raise DuplicateEventError(str(event.event_id))

    filing = _Filing()
    outcome = await _route(event, local, crm, registry, region_of, now, filing)
    to_tell = () if filing.waits else tuple(dict.fromkeys([*filing.dossiers, *filing.corrected]))

    recorded = await local.execute(
        pg_insert(ProcessedEventModel)
        .values(
            event_id=event.event_id,
            id_community=event.id_community,
            event_type=event.event_type,
            outcome=int(outcome),
            to_sync=list(to_tell) or None,
            ends_correction=filing.ends,
        )
        .on_conflict_do_nothing()
    )
    if not recorded.rowcount:
        raise DuplicateEventError(str(event.event_id))  # processed concurrently
    return RoutingResult(
        outcome=outcome,
        dossiers=tuple(dict.fromkeys(filing.dossiers)),
        changes=tuple(filing.changes),
        notes=tuple(filing.notes),
        to_sync=() if filing.waits_for_another else to_tell,
    )


def _ended_by(event: CoreEvent) -> str | None:
    """The correction this event is the last of: nothing more is to come of it,
    whatever becomes of the event. One that cannot be read ends none; it is an
    error only where it is to be filed."""
    try:
        change = change_of(event)
    except EventError:
        return None
    if change is None or not ends_a_correction(change.payload):
        return None
    return in_operation(str(correction_of(change.payload)), change.id_sharing_operation)


async def still_to_tell(local: AsyncSession, event: CoreEvent) -> tuple[int, ...]:
    """What an event already filed has yet to bring in line in the core
    (``RoutingResult.to_sync``): something while its worker died in between.
    Nothing while another operation of its correction is midway: what it holds
    is told on that one's last event (``_elsewhere``)."""
    found = await local.execute(
        select(ProcessedEventModel.to_sync, ProcessedEventModel.ends_correction).where(
            ProcessedEventModel.event_id == event.event_id,
            ProcessedEventModel.id_community == event.id_community,
        )
    )
    left, ends = found.tuples().one_or_none() or (None, None)
    if left and ends is not None:
        correction, _, operation = ends.rpartition(":")
        touched = await _touched_elsewhere(local, event, correction, int(operation) or None)
        if _midway(touched, correction, await _ends(local, event, correction)):
            return ()
    return tuple(left or ())


async def told(local: AsyncSession, event: CoreEvent) -> None:
    """The core was told of the event, or the failure is on its procedures for
    the daily job. The caller commits."""
    await local.execute(
        update(ProcessedEventModel)
        .where(
            ProcessedEventModel.event_id == event.event_id,
            ProcessedEventModel.id_community == event.id_community,
        )
        .values(to_sync=None)
    )


async def _route(
    event: CoreEvent,
    local: AsyncSession,
    crm: EngineCrmRead,
    registry: PluginRegistry,
    region_of: RegionOf,
    now: datetime.datetime | None,
    filing: _Filing,
) -> EventOutcome:
    state = await crm.module_state(event.id_community)
    period = await reconcile_activation(local, event.id_community, state, now=now)
    filing.ends = _ended_by(event)
    if period is None:
        return EventOutcome.MODULE_DISABLED
    plugin = plugin_for(registry, state.regulator)
    if plugin is not None:
        # The first event of a period may come before anyone opens the
        # dashboard: the photo is taken here as well.
        taken = period.baseline_json
        await ensure_baseline(
            local,
            crm,
            plugin,
            period,
            now=now or datetime.datetime.now(datetime.UTC),
            region_of=region_of,
        )
        filing.corrected += just_told(period, taken)  # what it told of the module off
    if event.occurred_at < period.enabled_at:
        return EventOutcome.BEFORE_ACTIVATION

    change = change_of(event)
    if change is None:
        logger.info("core event type %s files nothing here", event.event_type)
        return EventOutcome.NO_PROCEDURE
    if plugin is not None and (moved := await _moved_unseen(local, event, change)) is not None:
        back, change = moved
        result = await route_event(
            back, local=local, crm=crm, registry=registry, region_of=region_of, now=now
        )
        filing.corrected += [*result.dossiers, *result.to_sync]
        filing.notes += result.notes
    outcome = await _file(event, change, period, local, crm, plugin, region_of, filing)
    correction, complete = correction_of(change.payload), ends_a_correction(change.payload)
    if correction is not None and more_to_come(change.payload):
        # One that comes back once the last one was handled (set aside after too
        # many failures, then replayed) completes the correction again.
        complete = await _is_over(local, event, correction, change.id_sharing_operation)
        filing.waits = not complete
    if correction is not None and complete:
        filing.ends = in_operation(correction, change.id_sharing_operation)
    # An older core does not say which event of a correction is the last.
    if plugin is not None and _is_a_step(change) and (complete or correction is None):
        filing.corrected += await tidy(
            local,
            plugin,
            event.id_community,
            change.id_sharing_operation,
            change.subject_ref,
            day=event.day,
            drop=complete,
            correction=correction,
        )
    if plugin is not None and complete:
        filing.corrected += await settle_correction(
            local, plugin, event.id_community, change, day=event.day
        )
    if correction is not None and complete:
        elsewhere = await _elsewhere(local, event, correction, change.id_sharing_operation)
        filing.waits_for_another = elsewhere is None
        filing.corrected += elsewhere or ()
    if _is_a_step(change):
        reflected = outcome == EventOutcome.ALREADY_REFLECTED
        filing.corrected += await _goes_on_over(local, event, change, reflected=reflected)
    return outcome


async def _ends(
    local: AsyncSession, event: CoreEvent, correction: str
) -> Sequence[ProcessedEventModel]:
    """The last event of the correction in each operation, those handled, and
    those replayed after it."""
    found = await local.scalars(
        select(ProcessedEventModel).where(
            ProcessedEventModel.id_community == event.id_community,
            ProcessedEventModel.ends_correction.startswith(f"{correction}:", autoescape=True),
        )
    )
    return found.all()


async def _is_over(
    local: AsyncSession, event: CoreEvent, correction: str, operation: int | None
) -> bool:
    ends = await _ends(local, event, correction)
    return in_operation(correction, operation) in {end.ends_correction for end in ends}


async def _touched_elsewhere(
    local: AsyncSession, event: CoreEvent, correction: str, operation: int | None
) -> Sequence[tuple[int | None, int | None]]:
    """(operation, procedure) of what the correction filed in its other ones."""
    found = await local.execute(
        select(ChangeModel.id_sharing_operation, ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == event.id_community,
            ChangeModel.payload_json["correction_id"].astext == correction,
            ChangeModel.id_sharing_operation.is_distinct_from(operation),
        )
        .distinct()
    )
    return found.tuples().all()


def _midway(
    touched: Sequence[tuple[int | None, int | None]],
    correction: str,
    ends: Sequence[ProcessedEventModel],
) -> bool:
    """Did the correction begin in an operation where it has not ended?"""
    begun = {in_operation(correction, operation) for operation, _dossier in touched}
    return bool(begun - {end.ends_correction for end in ends})


async def _elsewhere(
    local: AsyncSession, event: CoreEvent, correction: str, operation: int | None
) -> list[int] | None:
    """The procedures the correction touched in its other operations, and those
    their last events left to tell. A meter moved from one to another is
    corrected in both, their events interleaved, and its rows are planned
    together: the core is told of both, once. None: one of them is midway, its
    last event tells of this one too."""
    touched = await _touched_elsewhere(local, event, correction, operation)
    ends = await _ends(local, event, correction)
    if _midway(touched, correction, ends):
        return None
    left = {dossier for end in ends for dossier in end.to_sync or ()}
    for end in ends:
        end.to_sync = None  # kept with this event from now on
    return sorted(left | {dossier for _other, dossier in touched if dossier is not None})


async def _goes_on_over(
    local: AsyncSession, event: CoreEvent, change: DetectedChange, *, reflected: bool
) -> list[int]:
    """A comeback that told the GRD nothing is kept, by its day, on the last
    step filed about the meter (``GOES_ON_OVER``): the CRM has a record from
    that day, which waits, and it is of the stay the GRD still has. An exit on
    that day takes it back. Returns the procedures of the steps with any: their
    badges say it."""
    day, steps = _change_day(change), await _steps(local, event, change)
    marked = {s.id: set(s.payload.get(GOES_ON_OVER) or ()) for s in steps}
    if change.kind in REMOVAL_KINDS:
        found = {i: days - {day} for i, days in marked.items()}
    else:
        found = dict(marked)
        if reflected and steps:
            last = max(steps, key=lambda s: s.id)
            found[last.id] = marked[last.id] | {day}
    for step in steps:
        if found[step.id] != marked[step.id]:
            payload = {k: v for k, v in step.payload.items() if k != GOES_ON_OVER}
            if found[step.id]:
                payload[GOES_ON_OVER] = sorted(found[step.id])
            step.change.payload_json = payload
    return [s.change.id_dossier for s in steps if found[s.id] and s.change.id_dossier is not None]


async def _moved_unseen(
    local: AsyncSession, event: CoreEvent, change: DetectedChange
) -> tuple[CoreEvent, DetectedChange] | None:
    """An exit said on its own (no correction) while the meter's last step is
    an exit still to come on another day, no entry between them: that one was
    moved, and nobody said so. crm-backend moves a step by its take-back and
    its new day; only a CRM that does not, or a module off at the time, leaves
    this. Read as already known (``_removal_reflected``), the GRD would keep
    the first day. Returns the take-back of that exit, to file first, and this
    exit as its new day: one correction, as crm-backend tells one."""
    day = _change_day(change)
    if (
        change.kind not in REMOVAL_KINDS
        or correction_of(change.payload) is not None
        or not _is_a_step(change)
    ):
        return None
    steps = await _steps(local, event, change)
    if not steps:
        return None
    carried = [s for s in steps if s.carried]
    last = steps[-1]
    if last.kind in REMOVAL_KINDS and last.carried:
        last = (moves(carried) or [last])[-1]
    if (
        last.kind != change.kind
        or not last.carried
        or not last.day
        or last.day == day
        or last.change.status == int(ChangeStatus.APPLIED)  # the GRD took it out
    ):
        return None
    low, high = sorted((last.day, day))
    if any(s.enters and s.day and low <= s.day <= high for s in moves(carried)):
        return None
    correction = f"moved-unseen-{event.event_id}"
    back = dataclasses.replace(
        event,
        event_id=uuid.uuid5(event.event_id, "taken back"),
        event_type=f"operation.{INVERSE[change.kind]}",
        payload={
            **event.payload,
            "effective_date": last.day,
            "reason": TAKEN_BACK,
            "correction_id": correction,
            "correction_last": False,
        },
    )
    told = {**change.payload, "correction_id": correction, "correction_last": True}
    return back, dataclasses.replace(change, payload=told)


def _is_a_step(change: DetectedChange) -> bool:
    """An entry or an exit of a meter, on a day."""
    return (
        change.subject_type == ChangeSubjectType.METER
        and change.id_sharing_operation is not None
        and change.kind in INVERSE
        and bool(_change_day(change))
    )


async def _file(
    event: CoreEvent,
    change: DetectedChange,
    period: ModuleActivationModel,
    local: AsyncSession,
    crm: EngineCrmRead,
    plugin: RegulatorPlugin | None,
    region_of: RegionOf,
    filing: _Filing,
) -> EventOutcome:
    if plugin is not None and is_known_entry(change):
        recorded = await record(
            local,
            plugin,
            period,
            event,
            change,
            photos=await _photo_dossiers(local, event.id_community),
            region_of=region_of,
        )
        if recorded is not None:
            if recorded.change is not None and recorded.change.id_dossier is not None:
                filing.dossiers.append(recorded.change.id_dossier)
                filing.changes.append(recorded.change.id)
            return recorded.outcome
    await _as_it_was_photographed(local, event, change)
    change = await _as_the_grd_has_it(local, event, change)
    if await _already_reflected(local, crm, period, event, change):
        return EventOutcome.ALREADY_REFLECTED
    if plugin is None:
        return EventOutcome.REGULATOR_NOT_SUPPORTED
    catalogue = plugin.catalogue()
    operations: list[int] = []
    if change.id_sharing_operation is None and any(
        e.definition.scope == "operation"
        for e in (
            *catalogue.handling(change.kind, event.day),
            *catalogue.absorbing(change.kind, event.day),
        )
    ):
        operations = await crm.operations_in_use(event.id_community, on=event.day)
    targets = await placements(
        local,
        catalogue,
        change,
        id_community=event.id_community,
        day=event.day,
        operations=operations,
    )
    for entry, placed in targets:
        filed = await file_change(
            local,
            plugin,
            entry,
            placed,
            id_community=event.id_community,
            day=event.day,
            at=event.occurred_at,
            source_event_id=event.event_id,
            region_of=region_of,
            context={"event_id": str(event.event_id)},
            notes=filing.notes,
        )
        if filed is not None:
            filing.dossiers.append(filed[0])
            filing.changes.append(filed[1])
    return EventOutcome.ROUTED if filing.changes else EventOutcome.NO_PROCEDURE


async def _already_reflected(
    local: AsyncSession,
    crm: EngineCrmRead,
    period: ModuleActivationModel,
    event: CoreEvent,
    change: DetectedChange,
) -> bool:
    """Is this change already known? An addition is when the core tracks it,
    when it is on the baseline still awaiting confirmation (spec: events in
    flight are "comparés à la photo"), or when a live procedure already
    carries it (a refused, lapsed or cancelled one carries nothing). Never
    while the meter's removal is what was last filed (``_leaving``): the
    addition is the meter coming back, whatever else knows it.

    A step a correction took back and announces again unchanged
    (``filing.step_announced_again``) is never already known: it cancels its
    take-back, or comes back where its take-back cancelled it.

    A step is told apart by its day (``_known_step``): taking back one the
    GRD never heard of (excluded, refused, lapsed) tells it nothing, and a
    correction's steps are each known, or new, by where the GRD has the meter
    just before their day.

    A removal is skipped only on positive evidence: the meter's removal is
    already filed (a live procedure or a deferral carries it) or in force
    with no addition since (the end of the operation removed it first), or
    nothing was ever authorised to leave (the meter's latest addition was
    excluded, refused, or its procedure lapsed, and the core holds no live
    episode of it). Short of that it is filed, because before the baseline is confirmed
    the annexe cannot know the meter was absent (spec, "Rangement", step 2)."""
    if asked(period.baseline_json or {}, change.kind, change.id_sharing_operation):
        return True  # the baseline asked whether it was done: its answer covers it
    if await step_announced_again(local, event.id_community, change):
        # A step one correction took back and announces again unchanged: what
        # else the meter holds (the moved step, a live addition) says nothing
        # of it; filed, it cancels its take-back (``filing._twin_take_back``)
        # or comes back where the take-back cancelled it (``_taken_back``).
        return False
    known = await _known_step(local, event, change)
    if known is not None:
        return known
    if change.kind in METER_ADDITIONS and await _leaving(local, event, change):
        return False
    if change.kind in REMOVAL_KINDS and change.id_sharing_operation is not None:
        return await _removal_reflected(local, crm, event, change)
    subject_type = _TRACKED_KINDS.get(change.kind)
    if subject_type is None or change.id_sharing_operation is None:
        return False
    operation = change.id_sharing_operation
    if period.baseline_confirmed_at is None and photographed(
        period.baseline_json or {}, int(subject_type), operation, change.subject_ref
    ):
        return True
    filed = await local.scalar(
        select(ChangeModel.id)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == event.id_community,
            ChangeModel.id_sharing_operation == operation,
            ChangeModel.subject_type == int(subject_type),
            ChangeModel.subject_ref == change.subject_ref,
            ChangeModel.kind == change.kind,
            or_(
                and_(
                    ChangeModel.status == int(ChangeStatus.ATTACHED),
                    DossierModel.status.in_(LIVE_STATUSES),
                ),
                # A deferral carries a change only while it waits on an open
                # draft: one stranded on a closed procedure carries nothing.
                and_(
                    ChangeModel.status == int(ChangeStatus.DEFERRED),
                    DossierModel.status.in_(OPEN),
                ),
            ),
        )
        .limit(1)
    )
    if filed is not None:
        return True
    on = _effective_day(event)
    tracked = await crm.tracked_subjects(
        id_community=event.id_community,
        id_sharing_operation=change.id_sharing_operation,
        subject_type=int(subject_type),
        refs=[change.subject_ref],
        on=on,
    )
    return change.subject_ref in tracked


async def _steps(local: AsyncSession, event: CoreEvent, change: DetectedChange) -> list[Step]:
    return await steps_of(
        local, event.id_community, change.id_sharing_operation, change.subject_ref
    )


async def _as_it_was_photographed(
    local: AsyncSession, event: CoreEvent, change: DetectedChange
) -> None:
    """The photo was taken after the core moved the step it found (by the
    correction's own first event, say): it shows the new day, and the core takes
    back the one it was on. The step is given that day: it is the one taken
    back, whatever the GRD knows of it."""
    day = _change_day(change)
    if (
        correction_of(change.payload) is None
        or change.subject_type != ChangeSubjectType.METER
        or change.id_sharing_operation is None
        or change.kind not in INVERSE
        or not day
        or day > event.day.isoformat()  # a step to come, on no photo
    ):
        return
    steps = [s for s in await _steps(local, event, change) if s.carried]
    last = steps[-1] if steps else None
    if (
        last is not None
        and last.asked
        and last.kind == INVERSE[change.kind]
        and last.change.detected_at > event.occurred_at
        and not any(s.day == day for s in steps)
    ):
        last.change.payload_json = {**last.payload, PHOTO_DAY: day}
        await local.flush()


async def _as_the_grd_has_it(
    local: AsyncSession, event: CoreEvent, change: DetectedChange
) -> DetectedChange:
    """The change, its day read against the step the GRD really has.

    A step the GRD has, moved in the CRM, is told by its take-back and its new
    day together. When neither reached the GRD (excluded, refused, lapsed,
    their draft cancelled), the CRM has the step on the new day and the GRD on
    the first one (``steps.held_instead``). The CRM then takes ITS step back,
    on the new day: what the GRD must take back is its own, on the first day.
    Announced again on that new day (another step was corrected), the step put
    down says no more than the last time: it is the GRD's that is announced
    again, and cancels its take-back."""
    day = _change_day(change)
    if (
        change.subject_type != ChangeSubjectType.METER
        or change.id_sharing_operation is None
        or change.kind not in INVERSE
        or not day
    ):
        return change
    correction = correction_of(change.payload)
    steps = await _steps(local, event, change)
    on_the_day = [s for s in steps if s.carried and s.day == day]
    if on_the_day and on_the_day[-1].kind == INVERSE[change.kind]:
        return change  # the GRD has, or will have, the very step
    for step in reversed(steps):
        if step.day != day or step.payload.get(LEFT_THE_CRM) not in (None, correction):
            continue
        instead = held_instead(step, steps)
        if instead is None:
            continue
        if step.kind != change.kind:
            _mark_left([step], correction)
        elif (
            correction is not None
            and not _went_along(step, steps)
            and any(
                s.carried
                and s.payload.get(ANNOUNCED_FOR) == day
                and correction_of(s.payload) == correction
                for s in steps
            )
        ):
            _mark_left([step], None)
        else:
            continue
        payload = {**change.payload, "effective_date": instead.day, ANNOUNCED_FOR: day}
        return dataclasses.replace(change, payload=payload)
    return change


def _change_day(change: DetectedChange) -> str:
    return str(change.payload.get("effective_date") or "")[:10]


def _mark_left(steps: Sequence[Step], correction: str | None) -> None:
    """The CRM took these steps back in that correction; None: they stand."""
    for step in steps:
        payload = {k: v for k, v in step.payload.items() if k != LEFT_THE_CRM}
        if correction is not None:
            payload[LEFT_THE_CRM] = correction
        step.change.payload_json = payload


async def _known_step(local: AsyncSession, event: CoreEvent, change: DetectedChange) -> bool | None:
    """What the meter's steps, told apart by their days, say of the change:
    known (nothing to file), to file (False), or None when they say nothing.

    The core takes a step back on the day it announced it. The inverse of a
    step the GRD does not hold (``_never_told``) takes back nothing; of one it
    holds, it is filed. Then, within a correction (crm-backend takes back every
    step from the first changed one, then announces them again), a step is not
    known because another one of the meter is live:

    - on a day the GRD was never told: the step stays out (excluding it holds
      until its day moves). One that only went along with the step before it
      (excluded, refused, lapsed with the entry it answers) stays out while
      that one stands on its day; moved, deleted or told since, it is read as a
      new step;
    - on a day nothing was filed for, the step after one the GRD was never told
      is one the annexe skipped (the comeback of a meter whose exit was
      excluded): taking it back is nothing either; announced again, it is new
      only if it changes where the GRD has the meter just before that day (with
      nothing told before, the untold step says it: the meter is where it was).
      Not the new day of a step the GRD has: it goes with its take-back
      (``new_day_of_a_sent_step``), and the tidying excludes both if they tell
      nothing."""
    inverse_kind = INVERSE.get(change.kind)
    day = _change_day(change)
    if (
        change.subject_type != ChangeSubjectType.METER
        or change.id_sharing_operation is None
        or inverse_kind is None
        or not day
    ):
        return None
    correction = correction_of(change.payload)
    steps = await _steps(local, event, change)
    live = [s for s in steps if s.carried]
    # A take-back never told is no step of the meter: the one it was to take
    # back stands, for the GRD, on its day.
    dead = [
        s
        for s in steps
        if not s.carried
        and s.never_told
        and "takes_back" not in s.payload
        and s.payload.get(LEFT_THE_CRM) in (None, correction)
    ]

    on_the_day = [s for s in live if s.day == day]
    taken = [s for s in dead if s.kind == inverse_kind and s.day == day]
    # The last word on that day is the step it takes back, unless it is itself
    # the take-back of another one, and the GRD was never told of a step there.
    word = on_the_day[-1] if on_the_day else None
    if word and word.kind == inverse_kind and (word.takes_back is None or not taken):
        return False
    if taken:
        if correction is not None:
            _mark_left(taken, correction)
        return True
    if correction is None:
        # The next step of the meter, whatever was filed last: a correction
        # announces again, after it, a step dated before it, and its take-backs
        # are no steps of the meter. Of the steps without a day, only the
        # photo's own says nothing here.
        photos = await _photo_dossiers(local, event.id_community)
        last = max(moves(live), key=lambda s: (s.day, s.id), default=None)
        if (
            last is not None
            and last.day
            and all(s.day or s.change.id_dossier in photos for s in live)
            and last.day < day
            and last.kind == inverse_kind
        ):
            return False
        return None
    if on_the_day:
        # Announced there, it is a step of its own: what is filed on that day
        # is the take-back of another one, or a step whose take-back told
        # nothing (the tidying leaves out the one too many), or the same step,
        # whose take-back was set aside: replayed, it cancels one of the two.
        return not announces(change)
    since = since_photo(live)
    same = [s for s in dead if s.kind == change.kind and s.day == day]
    if same and changed_nothing(same[-1]):
        # Out of the draft for as long as it changes nothing.
        return in_before(day, since, steps) is (change.kind in METER_ADDITIONS)
    if same and not _went_along(same[-1], steps):
        _mark_left(same, None)  # still a step of the meter, still out
        return True

    moved = announces(change)
    before = standing_before(day, since)
    kept_out = [s for s in dead if LEFT_THE_CRM not in s.payload and s.day < day]
    previous = max(kept_out, key=lambda s: s.day, default=None)
    if previous is not None and (before is None or before[0] < previous.day):
        if previous.kind == change.kind:
            # It takes back the step that followed ``previous``, never filed
            # (a step the CRM moves is announced ``configuration``: a new one).
            if not moved:
                return True
        elif before is None:
            # Nothing told before it: the meter is where the first of them
            # found it, in before an exit, out before an entry.
            return min(kept_out, key=lambda s: s.day).kind != change.kind
    if before is None:
        # The first step of the meter, moved: it finds the meter where the first
        # one did. The live ones are later steps, their take-backs, or its own.
        new = in_before(day, since, steps) is (change.kind in REMOVAL_KINDS)
        return False if moved and new else None
    if before[1] != change.kind:
        return False
    return not await new_day_of_a_sent_step(local, event.id_community, change, steps)


def _went_along(step: Step, steps: Sequence[Step]) -> bool:
    """Was ``step`` never told only because it followed another one, which no
    longer stands where it was (``LEFT_THE_CRM``)? The one it was excluded with
    says which, wherever that one was filed (the exit of an entry refused in
    another procedure); refused or lapsed with its procedure, the one before it
    there, put down by that same answer and not before it (excluded by hand,
    say). Not when the GRD has that one on another day: ``step`` answers it
    there, and was put down for itself."""
    why = step.payload.get("excluded") or {}
    named = why.get("addition") or why.get("answers")
    if named is not None:
        owner = next((s for s in steps if s.id == int(named)), None)
        while owner is not None and "refiled" in owner.payload:
            again = int(owner.payload["refiled"]["change"])
            owner = next((s for s in steps if s.id == again), None)
    elif why.get("reason") not in (None, "procedure_cancelled"):
        return False  # a manager excluded it, on its own
    else:
        before = [
            s
            for s in steps
            if not s.carried
            and s.never_told
            and s.kind == INVERSE[step.kind]
            and s.change.id_dossier == step.change.id_dossier
            and s.change.status == step.change.status
            and (s.payload.get("excluded") or {}).get("reason") == why.get("reason")
            and s.day < step.day
        ]
        owner = sorted(before, key=lambda s: s.day)[-1] if before else None
    return (
        owner is not None
        and owner.payload.get(LEFT_THE_CRM) is not None
        and held_instead(owner, steps) is None
    )


async def _leaving(local: AsyncSession, event: CoreEvent, change: DetectedChange) -> bool:
    """Is the meter's removal the last thing filed about it, still carried by a
    live procedure (in a draft, deferred on one, or sent) or in force? In a
    draft the addition may undo it (``engine.filing._open_inverse``); sent, it
    is followed by the addition; in force, the meter is out and the addition
    brings it back, even while a baseline that photographed it before it left
    awaits confirmation. Skipped as already reflected, the addition would leave
    the GRD removing a meter that stays. The last change that still counts, of any
    status (an addition since, even in force, answers the removal): a change
    cancelled, excluded or refused carries nothing, and neither does the
    baseline's record of a meter it found active or gone (written APPLIED at
    confirmation, it describes the photo, older than any event). The take-back
    of another exit is no addition: the last of the meter's own steps says
    it."""
    removal = INVERSE[change.kind]
    photos = await _photo_dossiers(local, event.id_community)
    last = (
        await local.execute(
            select(
                ChangeModel.kind,
                ChangeModel.status,
                DossierModel.status,
                ChangeModel.payload_json["takes_back"].astext,
            )
            .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
            .where(
                ChangeModel.id_community == event.id_community,
                ChangeModel.id_sharing_operation == change.id_sharing_operation,
                ChangeModel.subject_type == int(change.subject_type),
                ChangeModel.subject_ref == change.subject_ref,
                ChangeModel.kind.in_((change.kind, removal)),
                ChangeModel.status.not_in(_CARRY_NOTHING),
                not_(
                    and_(
                        ChangeModel.status == int(ChangeStatus.APPLIED),
                        ChangeModel.id_dossier.in_(photos),
                        ChangeModel.payload_json.op("?")("baseline"),  # ``photo.recorded``
                    )
                ),
            )
            .order_by(ChangeModel.id.desc())
            .limit(1)
        )
    ).first()
    if last is None:
        return False
    if last[0] != removal:
        if last[3] is None:
            return False
        steps = [s for s in await _steps(local, event, change) if s.carried]
        own = moves([s for s in steps if not recorded(s.change, photos)])
        return bool(own) and not own[-1].enters
    status, holder = last[1], last[2]
    return (
        # In force, or what the photo found (``Step.asked``): the CRM may say no
        # more on which day that one left (``_known_step``).
        status in (int(ChangeStatus.APPLIED), int(ChangeStatus.PENDING))
        or (status == int(ChangeStatus.DEFERRED) and holder in OPEN)
        or (status == int(ChangeStatus.ATTACHED) and holder in LIVE_STATUSES)
    )


async def _photo_dossiers(local: AsyncSession, id_community: int) -> list[int]:
    """The community's baseline procedures: where the baseline's own records of
    what its photo found are written, APPLIED. An addition a "not notified" or
    "in progress" answer files carries the baseline's marker too, but in a
    procedure of its own: applied, it is a change like any other."""
    baselines = await local.scalars(
        select(ModuleActivationModel.baseline_json).where(
            ModuleActivationModel.id_community == id_community
        )
    )
    return [int(b["id_dossier"]) for b in baselines if b and b.get("id_dossier")]


async def _removal_reflected(
    local: AsyncSession, crm: EngineCrmRead, event: CoreEvent, change: DetectedChange
) -> bool:
    operation = int(change.id_sharing_operation or 0)
    steps = await _steps(local, event, change)
    if not steps:
        return False
    day = _change_day(change)
    last = steps[-1]
    if last.kind in REMOVAL_KINDS and last.carried and correction_of(change.payload) is None:
        # The take-back of a comeback is no removal: the last of the meter's
        # own steps says it.
        last = (moves([s for s in steps if s.carried]) or [last])[-1]
    # Within a correction the last change may be the take-back of a later
    # step: only a removal of that very day is this one.
    if (
        last.kind in REMOVAL_KINDS
        and last.carried
        and (correction_of(change.payload) is None or last.day == day)
    ):
        return True
    entry = next((s for s in reversed(steps) if s.enters), None)
    if entry is None or not entry.never_told:
        return False
    before = standing_before(day, [s for s in steps if s.carried])
    if before is not None and before[1] in REMOVAL_KINDS:
        # Out already when the entry never told came. The core's row may still
        # say it is in: that exit's own day is to come.
        return True
    # A lapsed entry leaves its row "to notify": the GRD does not have the
    # meter for all that.
    live = await crm.live_episode(
        event.id_community,
        id_sharing_operation=operation,
        subject_type=int(ChangeSubjectType.METER),
        subject_ref=change.subject_ref,
        told=True,
    )
    return live is None


def _effective_day(event: CoreEvent) -> datetime.date:
    for key in ("effective_date", "start_date"):
        value = event.payload.get(key)
        if isinstance(value, str):
            try:
                return datetime.date.fromisoformat(value[:10])
            except ValueError:
                break
    return event.day
