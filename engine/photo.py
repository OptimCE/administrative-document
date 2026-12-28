"""What the baseline's photo finds, as steps of the meters.

A meter the photo finds in an operation came into it before the annexe looked;
one it finds gone left it. Each is a step of the meter like those the core
announces next, and older than them: it is written with the photo, on its day
in the CRM (``steps.PHOTO_DAY``), ``PENDING`` until a manager says what the GRD
knows of it. The core's next events are filed against it at once (the exit of
that entry, the take-back of that exit), as they are against any other step.

So the answer decides of that one step, and of nothing filed since:

- the GRD has it (``active``, ``ended``): in force, on the baseline procedure;
- it was sent (``in_progress``): in a procedure born sent;
- nobody notified it (``not_notified``): in a draft (``file``). There, what the
  core took back or deleted meanwhile was never told: the step goes, and its
  take-back with it, unless a manager sent that one before answering. The
  meter's other steps waiting join it, as they would have had the answer come
  first. What was sent stays as it was sent, and is read after the step.

Until then nothing shows: no badge in the core (``engine.effects`` does not
read it), no line in a procedure.

A baseline nobody answered before the module went off is taken up by the next
period, in the same procedure (``carry_over``): the photo is taken again, and
the question about a meter goes on as long as it is about the same stay.
"""

from __future__ import annotations

import datetime
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.contracts import REMOVAL_KINDS, RegulatorPlugin
from engine.events import INVERSE, DetectedChange
from engine.filing import (
    RegionOf,
    content_changed,
    context_of_procedure,
    draft_for,
    open_draft,
    placements,
    recompute,
)
from engine.lifecycle import LifecycleError, cancel_if_emptied
from engine.steps import (
    METER_ADDITIONS,
    PHOTO_DAY,
    Step,
    announced_as,
    correction_of,
    in_on,
    mid_correction,
    moves,
    place_of,
    since_photo,
    steps_of,
)
from engine.tidying import tidy
from ports.crm_engine import EngineCrmRead
from shared.const import ChangeStatus, ChangeSubjectType
from shared.models.local_models import ChangeModel, DossierModel, ModuleActivationModel

METER_ADDED, METER_REMOVED = "meter_added", "meter_removed"

_METER = int(ChangeSubjectType.METER)
_ASKED = int(ChangeStatus.PENDING)
_IN_FORCE = int(ChangeStatus.APPLIED)

#: On a step still asked about: the day the CRM put right since the photo, of
#: an entry the GRD has (``engine.known_entry``).
KNOWN_DAY = "known_day"

Subject = tuple[int, str]  # (operation, EAN)


def is_meter(item: Mapping[str, Any]) -> bool:
    return int(item["subject_type"]) == _METER


def _subject(item: Mapping[str, Any]) -> Subject:
    return int(item["id_sharing_operation"]), str(item["subject_ref"])


async def asked_steps(local: AsyncSession, dossier_id: int) -> dict[str, ChangeModel]:
    """The steps of a baseline procedure nobody answered, by their item's key."""
    rows = await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_dossier == dossier_id, ChangeModel.status == _ASKED
        )
    )
    return {str((c.payload_json or {})["baseline"]["item"]): c for c in rows}


def recorded(change: ChangeModel, photos: Collection[int]) -> bool:
    """Is ``change`` what the baseline (``photos``: its procedures) says of its
    photo, older than any event? Not so a meter that is back, said in force: it
    has a day of its own (``engine.baseline``)."""
    return change.id_dossier in photos and "baseline" in (change.payload_json or {})


async def written(local: AsyncSession, baseline: Mapping[str, Any]) -> bool:
    """Has each meter of this photo, unanswered, its step? An older version
    wrote none (nor does this one leave any when it is put back to that one)."""
    asked = {item["key"] for item in baseline.get("items", ()) if is_meter(item)}
    return not asked or asked <= (await asked_steps(local, int(baseline["id_dossier"]))).keys()


@dataclass
class TakenUp:
    """A photo taken again: what it asks, by its items; the keys of those with no
    step to write. Of the photo of an older version, also, by the item's key:
    when the period of that photo opened; what the core took back since of the
    step the item asks about; and the day the CRM has the step on now, when
    nobody filed it."""

    items: list[dict[str, Any]]
    written: set[str] = field(default_factory=set)
    since: dict[str, datetime.datetime] = field(default_factory=dict)
    taken_back: dict[str, ChangeModel] = field(default_factory=dict)
    untold: dict[str, str] = field(default_factory=dict)


# -- with the photo ----------------------------------------------------------------


async def write(
    local: AsyncSession,
    crm: EngineCrmRead,
    period: ModuleActivationModel,
    dossier: DossierModel,
    found: Sequence[tuple[Mapping[str, Any], DetectedChange]],
    *,
    since: Mapping[str, datetime.datetime],
    taken_back: Mapping[str, ChangeModel],
    code: str,
    now: datetime.datetime,
    day: datetime.date,
) -> None:
    """A step for each meter the photo lists (its item, and the change it is).
    ``since``: when the period of the photo opened, for those one of an older
    version lists. They were found then: all that was said of the meter from
    then on follows its step, and what took it back is told so."""
    busy = await _busy(local, period.id_community)
    for item, change in found:
        then = since.get(item["key"])
        step = ChangeModel(
            id_community=period.id_community,
            id_sharing_operation=change.id_sharing_operation,
            kind=change.kind,
            subject_type=int(change.subject_type),
            subject_ref=change.subject_ref,
            payload_json=dict(change.payload),
            source_event_id=None,
            procedure_code=code,
            status=_ASKED,
            id_dossier=dossier.id,
            detected_at=then or now,
        )
        local.add(step)
        if _subject(item) in busy:
            await local.flush()
            if (back := taken_back.get(item["key"])) is not None:
                back.payload_json = {**(back.payload_json or {}), "takes_back": step.id}
            await _announced_behind(local, crm, step, since=then, day=day)
    await local.flush()


_FILED = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED), _IN_FORCE)


async def _busy(
    local: AsyncSession,
    id_community: int,
    *,
    but: Collection[int] = (),
    statuses: Collection[int] = _FILED,
) -> dict[Subject, tuple[int, datetime.datetime]]:
    """The meters a procedure holds a step of, ``but`` these changes: the
    number of the last one, and when the last was said."""
    rows = await local.execute(
        select(
            ChangeModel.id_sharing_operation,
            ChangeModel.subject_ref,
            func.max(ChangeModel.id),
            func.max(ChangeModel.detected_at),
        )
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_type == _METER,
            ChangeModel.id_sharing_operation.is_not(None),
            ChangeModel.kind.in_([*METER_ADDITIONS, *REMOVAL_KINDS]),
            ChangeModel.id.not_in(but),
            ChangeModel.status.in_(statuses),
        )
        .group_by(ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
    )
    return {(int(o), str(r)): (last, at) for o, r, last, at in rows.tuples() if o is not None}


async def carry_over(
    local: AsyncSession,
    period: ModuleActivationModel,
    dossier: DossierModel,
    before: ModuleActivationModel,
    items: Sequence[dict[str, Any]],
    *,
    on: datetime.date,
    left: Mapping[Subject, datetime.date],
) -> TakenUp:
    """The photo taken again (``items``) of a baseline nobody answered. A
    meter's question goes on while it is about the same stay: the steps filed
    since still have the meter where the photo finds it, or none was. Its day is
    the one the CRM has now, unless what was filed since brought the meter
    there. A meter the photo no longer lists is still asked about when something
    was filed about it meanwhile; otherwise nobody has anything to tell of it.

    The photo of an older version wrote no step (``written``): they are written
    now, for the meters it lists too (``write``), on the day the CRM had each
    when that photo was taken: that of the step taken back since, else the
    photo's, else (``left``) the day the CRM has the meter out from."""
    steps = await asked_steps(local, dossier.id)
    busy = await _busy(local, period.id_community)

    def followed(item: Mapping[str, Any], step: ChangeModel | None) -> bool:
        """Was anything filed about the meter since the question?"""
        last, at = busy.get(_subject(item), (0, None))
        if at is None:
            return False
        return at >= before.enabled_at if step is None else last > step.id or at > step.detected_at

    asked_then = before.baseline_json or {}
    then = {(item["key"], item["change"]) for item in asked_then.get("items", ())}
    found = TakenUp([])
    asked, written = found.items, found.written

    async def first_written(item: dict[str, Any], now_on: str | None = None) -> dict[str, Any]:
        """The item of an older photo, on the day its step was on then.
        ``now_on``: the day the photo of now finds that step on."""
        key = item["key"]
        kind = METER_REMOVED if item["change"] == "removed" else METER_ADDED
        operation, ean = _subject(item)
        all_ = await steps_of(local, period.id_community, operation, ean)
        found.since[key] = before.enabled_at
        back = _unnamed(kind, all_, since=before.enabled_at, until=str(asked_then["on"]))
        if back is None:
            return item
        found.taken_back[key] = back.change
        if now_on is not None and not any(s.kind == kind and s.day == now_on for s in all_):
            found.untold[key] = now_on
        return {**item, PHOTO_DAY: back.day}

    for item in items:
        step = steps.pop(item["key"], None)
        if step is None or not is_meter(item):
            if step is None and is_meter(item) and (item["key"], item["change"]) in then:
                item = await first_written(item, item.get(PHOTO_DAY))
            asked.append(item)
            continue
        if not followed(item, step):
            # Nothing filed about it: seen anew, on the day the CRM has it now.
            step.payload_json = {
                k: v for k, v in (step.payload_json or {}).items() if k != KNOWN_DAY
            }
        else:
            all_ = await steps_of(
                local, period.id_community, step.id_sharing_operation, step.subject_ref
            )
            today = on.isoformat()
            carried = since_photo([s for s in all_ if s.carried])
            if in_on(today, carried, all_) is not (step.kind in METER_ADDITIONS):
                step.status = int(ChangeStatus.CANCELLED)  # another stay since
                asked.append(item)
                continue
            there = [s for s in moves(carried) if s.day <= today]
            last = max(there, key=lambda s: (s.day, s.id), default=None)
            if last is None or last.id != step.id:
                # The meter is there by what was filed since, which goes by the
                # day of the question: not the CRM's of now.
                item = {**item, PHOTO_DAY: (step.payload_json or {}).get(PHOTO_DAY)}
        asked.append(item)
        written.add(item["key"])
        _asked_again(step, period, item)
    listed = {item["key"] for item in items}
    for item in asked_then.get("items", ()):
        if item["key"] in listed or not is_meter(item):
            continue
        step = steps.pop(item["key"], None)
        if followed(item, step):
            if step is not None:
                _asked_again(step, period, item)
                written.add(item["key"])
            else:
                out = left.get(_subject(item))
                day = item.get("start_date") or (out.isoformat() if out else None)
                item = await first_written({**item, PHOTO_DAY: day})
            asked.append(item)
        elif step is not None:
            step.status = int(ChangeStatus.CANCELLED)
    await local.flush()
    return found


def _unnamed(
    kind: str, steps: Sequence[Step], *, since: datetime.datetime, until: str
) -> Step | None:
    """The take-back of the step of ``kind`` an older photo found, there by the
    day ``until``. That version had no step to name, and told it by the core's
    reason: the first one that takes back no other step filed."""
    ids = {s.id for s in steps}
    for step in steps:
        if (
            step.carried
            and step.kind == INVERSE[kind]
            and step.change.detected_at >= since
            and step.payload.get("reason") == "configuration_deleted"
            and step.takes_back not in ids
            and "" < step.day <= until
            and not any(s.carried and s.kind == kind and s.day == step.day for s in steps)
        ):
            return step
    return None


def _asked_again(step: ChangeModel, period: ModuleActivationModel, item: Mapping[str, Any]) -> None:
    payload = dict(step.payload_json or {})
    payload |= {k: v for k, v in item.items() if k in payload}
    payload["baseline"] = {"period": period.id, "item": item["key"]}
    step.payload_json = payload


# -- once it is answered -------------------------------------------------------------


async def file(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    change: ChangeModel,
    *,
    day: datetime.date,
    region_of: RegionOf,
    context: dict[str, Any],
) -> None:
    """Nobody notified the step ``change``: into the draft it goes to when
    nothing waits about the meter, or out with what took it back meanwhile."""
    subject = _detected(change)
    targets = await placements(
        local,
        plugin.catalogue(),
        subject,
        id_community=change.id_community,
        day=day,
        paired=False,
    )
    if not targets:
        raise LifecycleError(f"{plugin.code} files no {change.kind}: cannot record it")
    definition = targets[0][0].definition
    steps = await steps_of(
        local, change.id_community, change.id_sharing_operation, change.subject_ref
    )
    touched: dict[int, bool] = {}  # did what the procedure notifies change?

    def touches(step: ChangeModel) -> None:
        if step.id_dossier is not None:
            notified = step.status == int(ChangeStatus.ATTACHED)
            touched[step.id_dossier] = touched.get(step.id_dossier, False) or notified

    payload = dict(change.payload_json or {})
    back = _undone_by(change, steps)
    moved = _half(back, steps)
    if back is not None and back.never_told and moved is not None:
        # Nor was its new day told: the one the CRM has it on.
        payload[PHOTO_DAY] = payload["effective_date"] = moved.day
        back = None
    if back is not None:
        draft = await open_draft(
            local, change.id_community, change.id_sharing_operation, definition, day
        )
        if back.waits:
            touches(back.change)
            _undo(change, back, steps)
        else:
            _over(change, back)
    else:
        _ctx, draft = await draft_for(
            local,
            plugin,
            definition,
            subject,
            id_community=change.id_community,
            day=day,
            region_of=region_of,
            context=context,
        )
        if any(s.takes_back == change.id for s in steps):
            # Taken back since, then announced again: the core said its day.
            payload["effective_date"] = payload.get(PHOTO_DAY)
        change.payload_json = payload
        _into(change, draft, definition.code)
        change.status = int(ChangeStatus.ATTACHED)
        touches(change)
    takes = (*definition.handles_change_kinds, *definition.absorbs_change_kinds)
    for step in steps:
        joins = step.waits and step.id != change.id and step.kind in takes
        if joins and draft is not None and step.change.id_dossier != draft.id:
            touches(step.change)
            _into(step.change, draft, definition.code)
            touches(step.change)
    await local.flush()
    for id_dossier, notified in touched.items():
        holding = await local.get(DossierModel, id_dossier)
        if holding is None:
            continue
        ctx = await context_of_procedure(local, plugin, holding)
        if notified:
            await content_changed(local, ctx, holding, day)
        if not await cancel_if_emptied(local, ctx, holding, day):
            await recompute(local, ctx, holding)


def _detected(change: ChangeModel) -> DetectedChange:
    return DetectedChange(
        kind=change.kind,
        subject_type=ChangeSubjectType(change.subject_type),
        subject_ref=change.subject_ref,
        id_sharing_operation=change.id_sharing_operation,
        payload=dict(change.payload_json or {}),
    )


def _into(change: ChangeModel, draft: DossierModel, code: str) -> None:
    change.id_dossier = draft.id
    change.procedure_code = code


def _undone_by(change: ChangeModel, steps: Sequence[Step]) -> Step | None:
    """What undoes the step ``change``, never told: its take-back, or the
    deletion of the meter when no other entry had come before it. It waits, or
    was sent already; or it was never told either (refused by a GRD that did not
    know the meter, or left out by hand): the CRM has the step no more, unless
    it announced it again since. Of those, the last says where it is."""
    for step in sorted(steps, key=lambda s: (not s.carried, s.id if s.carried else -s.id)):
        if not (step.carried or (step.never_told and step.id > place_of(change))):
            continue
        if step.takes_back == change.id:
            return step
        deleted = step.payload.get("reason") == "meter_deleted"
        if deleted and step.takes_back is None and step.kind == INVERSE[change.kind]:
            since = [s for s in steps if change.id < s.id < step.id and s.carried]
            if not any(s.enters and s.takes_back is None for s in since):
                return step
    return None


def _half(back: Step | None, steps: Sequence[Step]) -> Step | None:
    """The new day of the step ``back`` takes back."""
    return next((s for s in steps if back and s.payload.get("corrects") == back.id), None)


def _over(change: ChangeModel, back: Step) -> None:
    """The GRD was sent ``back``, and with it where the meter is now, or has
    nothing to hear of either: nothing is left to tell of the step."""
    marker = {"by": back.id, "correction_id": correction_of(back.payload), "deferred": False}
    change.payload_json = {**(change.payload_json or {}), "taken_back": marker}
    change.status = int(ChangeStatus.CANCELLED)


def _undo(change: ChangeModel, back: Step, steps: Sequence[Step]) -> None:
    """Both cancelled, as when a draft holds the step taken back
    (``filing.file_change``); its new day is a step of its own, that goes on
    with this one's badge unless it goes on with that of one announced behind
    (``_announced_behind``)."""
    half = _half(back, steps)
    if half is not None:
        half.change.payload_json = {k: v for k, v in half.payload.items() if k != "corrects"}
    marker = {"by": back.id, "correction_id": correction_of(back.payload), "deferred": False}
    if half is not None and half.carried:
        handed = any(announced_as(s.change) == half.id for s in steps)
        marker |= {} if handed else {"answered_by": half.id}
    change.payload_json = {**(change.payload_json or {}), "taken_back": marker}
    change.status = back.change.status = int(ChangeStatus.CANCELLED)
    change.id_dossier = back.change.id_dossier
    change.procedure_code = back.change.procedure_code


async def settle(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    answered: Sequence[ChangeModel],
    *,
    day: datetime.date,
) -> list[int]:
    """Every step answered, the drafts of the meters something else was filed
    about are tidied, as after an event. Returns the procedures of those, whose
    badges are to be brought in line. A meter whose correction is midway waits
    for its last event, which does both."""
    if not answered:
        return []
    id_community = answered[0].id_community
    asked = {change.id for change in answered}
    touched: list[int] = []
    others = await _busy(local, id_community, but=asked, statuses=list(ChangeStatus))
    for change in answered:
        operation, ean = change.id_sharing_operation, change.subject_ref
        if (operation, ean) not in others:
            continue
        if change.status != _IN_FORCE:
            _arrived(change, await steps_of(local, id_community, operation, ean), day)
        if await mid_correction(local, id_community, ean):
            continue
        touched += await tidy(local, plugin, id_community, operation, ean, day=day)
        touched += [
            step.change.id_dossier
            for step in await steps_of(local, id_community, operation, ean)
            if step.id not in asked and step.change.id_dossier is not None
        ]
    return sorted(set(touched))


def _arrived(change: ChangeModel, steps: Sequence[Step], day: datetime.date) -> None:
    """The entry ``change`` was moved, and its new day is in force: whether that
    brought the meter in waited for the answer (``engine.effects.arrivals``). The
    GRD did not have it there before: the daily job tells the member."""
    backs = {s.id for s in steps if s.takes_back == change.id}
    for step in steps:
        moved = step.enters and step.payload.get("corrects") in backs
        if moved and step.change.status == _IN_FORCE:
            payload = {k: v for k, v in step.payload.items() if k != "late_told"}
            step.change.payload_json = {"late_written": day.isoformat(), **payload}


# -- a step older than those filed --------------------------------------------------


async def _announced_behind(
    local: AsyncSession,
    crm: EngineCrmRead,
    first: ChangeModel,
    *,
    since: datetime.datetime | None,
    day: datetime.date,
) -> None:
    """``first``, just found, is written after steps that follow it: those
    planned before for a day still to come, an exit only as long as the CRM has
    it (one it has no more is older than the photo, which finds the meter
    there). A meter's steps are read in the order they were filed: they are
    announced again behind it, each as it was, in its own draft. A photo of an
    older version (``since``) is followed by all that was said after it: one the
    GRD has comes after it too, and stays the row it is (``steps.place_of``)."""
    operation, ean = first.id_sharing_operation, first.subject_ref
    steps = await steps_of(local, first.id_community, operation, ean)

    async def stands(step: Step) -> bool:
        on = datetime.date.fromisoformat(step.day)
        eve = on - datetime.timedelta(days=1)
        meter = (first.id_community, operation or 0, ean)
        return step.enters or await crm.leaving_on(*meter, since=eve) == on

    to_come = [s for s in steps if s.waits and s.day > day.isoformat()]
    planned = {s.id for s in to_come if await stands(s)}

    def follows(step: Step) -> bool:
        if since is not None and step.change.detected_at >= since:
            return step.carried and step.id != first.id
        return step.id in planned

    became: dict[int, int] = {}
    last = first.id
    for step in sorted(filter(follows, steps), key=lambda s: (place_of(s.change), s.id)):
        old = step.change
        if step.held:
            old.payload_json = {**step.payload, "announced_again": last + 1}
            continue
        apart = ("episode", "announced_again")
        again = ChangeModel(
            id_community=old.id_community,
            id_sharing_operation=old.id_sharing_operation,
            kind=old.kind,
            subject_type=old.subject_type,
            subject_ref=old.subject_ref,
            payload_json={k: v for k, v in step.payload.items() if k not in apart},
            source_event_id=old.source_event_id,
            procedure_code=old.procedure_code,
            status=old.status,
            id_dossier=old.id_dossier,
            detected_at=old.detected_at,
        )
        deferred = old.status == int(ChangeStatus.DEFERRED)
        old.source_event_id = None  # one change per event and procedure
        old.status = int(ChangeStatus.CANCELLED)
        await local.flush()
        local.add(again)
        await local.flush()
        became[old.id] = last = again.id
        marker = {"by": first.id, "correction_id": None, "deferred": deferred}
        old.payload_json = {**step.payload, "taken_back": {**marker, "answered_by": again.id}}
        steps.append(Step(again, step.holder))
    for step in steps:
        if step.id not in became:
            step.change.payload_json = renamed(step.payload, became)
    await local.flush()


def renamed(payload: Mapping[str, Any], became: Mapping[int, int]) -> dict[str, Any]:
    """``payload``, the changes it names by their new number."""
    named = {**payload}
    for key in ("corrects", "ends", "refiled_from", "takes_back"):
        if payload.get(key) in became:
            named[key] = became[payload[key]]
    for key, inner in (
        ("deferred", "waits_with"),
        ("excluded", "addition"),
        ("excluded", "answers"),
        ("refiled", "change"),
        ("taken_back", "answered_by"),
        ("taken_back", "by"),
    ):
        held = named.get(key)
        if isinstance(held, Mapping) and held.get(inner) in became:
            named[key] = {**held, inner: became[held[inner]]}
    return named
