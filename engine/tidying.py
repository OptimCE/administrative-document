"""A draft holds only what changes something for the GRD.

Every step of a meter is filed as the CRM announces it, on its own. What became
of the others since may leave it without an object: the exit of an entry the
GRD has just refused, the comeback of a meter whose exit lapsed, the take-back
of an exit sent for a meter that never came. Notified all the same, that last
one, an entry, would bring into the operation a meter nobody wants there.

So once a correction is complete, and after a refusal or a lapse:

- a step that puts the meter where the GRD has it already is excluded;
- so is a take-back that tells nothing (``steps.tells_nothing``), with the new
  day of its step. The GRD keeps a step the CRM no longer has, which changes
  nothing: it is taken back the day it would count again (``_missed``: the
  entry it answers is filed again, another one comes before it);
- a take-back whose own step was refused or lapsed is excluded alone, its new
  day is a step like any other; or takes back, when the refused step was itself
  a correction, the one the GRD is left with (both go when the CRM has it on
  that day again). When the next correction was sent already, the one the GRD
  is left with is taken back too (``_overtaken``).

What is left in a draft and would tell the GRD nothing for as long as a deferred
step is not notified (``steps.waits_for``) waits with it.

Nothing is decided on what nobody knows (``steps.in_before``: a meter the
baseline has not placed yet; ``steps.leads``: a step without a day whose place
among the others is not known).
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.contracts import REMOVAL_KINDS, RegulatorPlugin
from engine.filing import (
    RegionOf,
    content_changed,
    context_of_procedure,
    file_change,
    recompute,
)
from engine.lifecycle import ENGINE_ACTOR, cancel_if_emptied
from engine.refiling import bare, detected
from engine.steps import (
    ADDITION_REFUSED,
    ANNOUNCED_FOR,
    CHANGES_NOTHING,
    ENDS,
    LEFT_THE_CRM,
    METER_ADDITIONS,
    Step,
    adds_nothing,
    correction_of,
    half_of,
    held_instead,
    in_on,
    in_order,
    place_of,
    steps_of,
    tells_nothing,
    tidied,
    waits_for,
)
from shared.const import ChangeStatus, ChangeSubjectType
from shared.models.local_models import ChangeModel, DossierModel


@dataclass(frozen=True)
class _Useless:
    """Steps of a draft to exclude, and the one they answer, never told."""

    steps: Sequence[Step]
    owner: Step | None


async def tidy_after(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    id_community: int,
    dossier_ids: Sequence[int],
    *,
    day: datetime.date,
    drop: bool = True,
    refused: bool = False,
) -> list[int]:
    """Every meter of procedures something was just decided about."""
    meters = await local.execute(
        select(ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_dossier.in_(dossier_ids),
            ChangeModel.id_sharing_operation.is_not(None),
            ChangeModel.subject_type == int(ChangeSubjectType.METER),
            ChangeModel.kind.in_([*METER_ADDITIONS, *REMOVAL_KINDS]),
        )
        .distinct()
        .order_by(ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
    )
    touched: list[int] = []
    for operation, ean in meters.tuples():
        touched += await tidy(
            local, plugin, id_community, operation, ean, day=day, drop=drop, refused=refused
        )
    return list(dict.fromkeys(touched))


async def tidy(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    id_community: int,
    operation: int | None,
    subject_ref: str,
    *,
    day: datetime.date,
    drop: bool = True,
    refused: bool = False,
    correction: str | None = None,
) -> list[int]:
    """One meter's steps in the open drafts. ``drop`` False: nothing is excluded
    but a take-back this tidying filed again (``_back_for_nothing``); what the
    GRD has and would count again is taken back all the same.
    ``refused``: a step excluded names the one never told it answered, and
    stays out for as long as that one. ``correction``: the one just complete.
    Returns the procedures touched."""
    touched: list[int] = []
    while True:
        steps = await steps_of(local, id_community, operation, subject_ref)
        if not in_order([s for s in steps if s.carried]):
            break
        _back_in_place(steps)
        if drop and (back := _astray(steps)) is not None:
            _take_back_instead(*back)
            await local.flush()
            continue
        useless = _useless(steps) if drop else _back_for_nothing(steps)
        if useless is not None:
            touched += await _exclude(local, plugin, useless, named=refused, day=day)
            continue
        if (missed := _missed(steps)) and (
            filed := await _file_again(local, plugin, missed, day=day)
        ):
            touched += filed
            continue
        break
    touched += await _wait(local, plugin, steps, correction, day=day)
    return list(dict.fromkeys(touched))


async def _wait(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    steps: Sequence[Step],
    correction: str | None,
    *,
    day: datetime.date,
) -> list[int]:
    """What ``steps.waits_for`` says, now that every step is there: a step the
    correction filed midway may have been read against others since moved."""
    changed: dict[int, bool] = {}  # by draft: does it notify other changes?
    now = datetime.datetime.now(datetime.UTC).isoformat()

    def moved(change: ChangeModel, to: ChangeStatus) -> None:
        change.status = int(to)
        if change.id_dossier is not None:
            changed[change.id_dossier] = True

    while (
        step := next(
            (
                s
                for s in steps
                if s.waits
                and s.deferred
                and _only_beside_another(s, correction)
                and waits_for(s, steps) is None
            ),
            None,
        )
    ) is not None:
        moved(step.change, ChangeStatus.ATTACHED)
        step.change.payload_json = {k: v for k, v in step.payload.items() if k != "deferred"}
    while (
        found := next(
            (
                (s, other)
                for s in steps
                if s.waits and not s.deferred and (other := waits_for(s, steps)) is not None
            ),
            None,
        )
    ) is not None:
        step, other = found
        moved(step.change, ChangeStatus.DEFERRED)
        step.change.payload_json = {
            **step.payload,
            "deferred": {"by": ENGINE_ACTOR, "at": now, "waits_with": other},
        }
    await local.flush()
    for draft_id in changed:
        draft = await local.get(DossierModel, draft_id)
        if draft is None:
            continue
        ctx = await context_of_procedure(local, plugin, draft)
        await content_changed(local, ctx, draft, day)
        await recompute(local, ctx, draft)
    return list(changed)


def _only_beside_another(step: Step, correction: str | None) -> bool:
    """Deferred by this correction, for what it read of the others then?"""
    deferred = step.payload.get("deferred") or {}
    return (
        correction is not None
        and correction_of(step.payload) == correction
        and "waits_with" in deferred
        and "deferral_carried" not in step.payload
    )


def _back_in_place(steps: Sequence[Step]) -> None:
    """A step the GRD keeps because what took it back never reached it (its
    new day, its deletion: refused, lapsed or put aside) is announced again by
    nobody. In the meter's sequence it comes after the steps dated before it,
    whenever those were announced (``effects`` reads two of one place by their
    days), and the step that ``ENDS`` it after it, unless taken back in turn."""
    kept = {s.takes_back for s in steps if s.takes_back is not None and s.never_told}
    struck = {s.takes_back for s in steps if s.takes_back is not None and s.carried}
    before = 0
    for step in sorted((s for s in steps if s.carried), key=lambda s: (s.day, s.id)):
        if step.takes_back is not None or not step.day:
            continue
        ends = ENDS in step.payload and step.id not in struck
        placed = (step.id in kept and step.held) or ends
        if placed and place_of(step.change) < before:
            step.change.payload_json = {**step.payload, "announced_again": before}
        before = max(before, place_of(step.change))


def _astray(steps: Sequence[Step]) -> tuple[Step, Step] | None:
    """A take-back whose step, a correction, was refused: with it the one the
    GRD has instead, when that is another day than the CRM's."""
    for back in steps:
        if not back.void or not back.waits:
            continue
        instead = _held_for(back, steps)
        if instead is not None and _put_back(back, instead, steps) is None:
            return back, instead
    return None


def _held_for(back: Step, steps: Sequence[Step]) -> Step | None:
    """What the GRD has in place of the refused step ``back`` takes back."""
    taken = next(s for s in steps if s.id == back.takes_back)
    return held_instead(taken, steps)


def _put_back(back: Step, instead: Step, steps: Sequence[Step]) -> Step | None:
    """The step the CRM moved back where the GRD still has it, waiting beside
    ``back``."""
    half = half_of(back, steps)
    return half if half is not None and half.day == instead.day else None


def _take_back_instead(back: Step, instead: Step) -> None:
    back.change.payload_json = {
        ANNOUNCED_FOR: back.day,
        **back.payload,
        "effective_date": instead.day,
        "takes_back": instead.id,
    }


def _useless(steps: Sequence[Step]) -> _Useless | None:
    if voids := [s for s in steps if s.void and s.waits]:
        back = min(voids, key=lambda s: _held_for(s, steps) is None)
        taken = next(s for s in steps if s.id == back.takes_back)
        instead = _held_for(back, steps)
        again = _put_back(back, instead, steps) if instead is not None else None
        return _Useless([back] if again is None else [back, again], taken)
    halves: set[int] = set()
    for back in (s for s in steps if s.waits and s.takes_back is not None):
        with_half = _with_half(back, steps)
        if tells_nothing(back, steps, without={s.id for s in with_half}):
            return _Useless(with_half, _never_told_before(back, steps, enters=back.enters))
        halves |= {s.id for s in with_half}
    for step in steps:
        if not step.waits or step.id in halves:
            continue
        others = [s for s in steps if s.carried and s.id != step.id]
        if adds_nothing(step, others, steps):
            return _Useless([step], _never_told_before(step, steps, enters=not step.enters))
    return None


def _with_half(back: Step, steps: Sequence[Step]) -> list[Step]:
    half = half_of(back, steps)
    return [back] if half is None else [back, half]


def _back_for_nothing(steps: Sequence[Step]) -> _Useless | None:
    """A take-back filed again because its step counted (``_missed``), once it
    does not any more: what made it count was undone."""
    by_us = {
        (s.payload.get("refiled") or {}).get("change")
        for s in steps
        if (s.payload.get("refiled") or {}).get("by") == ENGINE_ACTOR
    }
    for back in (s for s in steps if s.waits and s.takes_back is not None and s.id in by_us):
        with_half = _with_half(back, steps)
        if tells_nothing(back, steps, without={s.id for s in with_half}):
            return _Useless(with_half, _never_told_before(back, steps, enters=back.enters))
    return None


def _never_told_before(step: Step, steps: Sequence[Step], *, enters: bool) -> Step | None:
    """The step the GRD was never told that leaves ``step`` without an object."""
    before = [
        s
        for s in steps
        if s.never_told and s.takes_back is None and s.enters == enters and s.day <= step.day
    ]
    before.sort(key=lambda s: (s.day, s.id))
    return before[-1] if before else None


def _missed(steps: Sequence[Step]) -> list[Step]:
    """The take-back excluded because it told nothing, and the new day of its
    step, once it would tell something: the step the GRD still has puts the
    meter where the others do not. Or the take-back refused after the step it
    came with was corrected in turn, and that sent: the GRD has the last day,
    and still the first."""
    last = {s.takes_back: s for s in steps if s.takes_back is not None}
    for taken in steps:
        back = last.get(taken.id)
        if back is None or not taken.held:
            continue
        if not tidied(back) and not _overtaken(back, last, steps):
            continue
        others = [s for s in steps if s.carried and s.id != taken.id]
        there = in_on(taken.day, others, steps)
        if there is None or there is taken.enters:
            continue
        half = next((s for s in steps if s.payload.get("corrects") == back.id), None)
        if half is not None and tidied(half) and LEFT_THE_CRM not in half.payload:
            return [back, half]
        return [back]
    return []


def _overtaken(back: Step, last: Mapping[int, Step], steps: Sequence[Step]) -> bool:
    if not back.never_told:
        return False
    moved = next((s for s in steps if s.payload.get("corrects") == back.id), None)
    later = last.get(moved.id) if moved is not None and moved.never_told else None
    return later is not None and later.sent


async def _exclude(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    useless: _Useless,
    *,
    named: bool,
    day: datetime.date,
) -> list[int]:
    owner = useless.owner if named else None
    now = datetime.datetime.now(datetime.UTC).isoformat()
    drafts: dict[int, bool] = {}  # did it notify one of them?
    for step in useless.steps:
        change = step.change
        why: dict[str, object] = {"reason": CHANGES_NOTHING}
        if owner is not None:
            refused = owner.change.status == int(ChangeStatus.REFUSED)
            if owner.enters and refused and not step.enters:
                why = {"reason": ADDITION_REFUSED, "addition": owner.id}
            else:
                why["answers"] = owner.id
        if change.id_dossier is not None:
            drafts[change.id_dossier] = drafts.get(change.id_dossier, False) or not step.deferred
        change.status = int(ChangeStatus.EXCLUDED)
        change.payload_json = {
            **(change.payload_json or {}),
            "excluded": {**why, "by": ENGINE_ACTOR, "at": now},
        }
    await local.flush()
    for draft_id, notified in drafts.items():
        draft = await local.get(DossierModel, draft_id)
        if draft is None:
            continue
        ctx = await context_of_procedure(local, plugin, draft)
        if notified:
            await content_changed(local, ctx, draft, day)
        if not await cancel_if_emptied(local, ctx, draft, day):
            await recompute(local, ctx, draft)
    return list(drafts)


def _region_of(holder: DossierModel) -> RegionOf:
    region = int(holder.region)
    return lambda _code: region


async def _file_again(
    local: AsyncSession, plugin: RegulatorPlugin, missed: Sequence[Step], *, day: datetime.date
) -> list[int]:
    touched: list[int] = []
    became: dict[int, int] = {}
    at = datetime.datetime.now(datetime.UTC)
    for step in missed:
        old = step.change
        holder = await local.get(DossierModel, old.id_dossier)
        entry = plugin.catalogue().in_force(str(old.procedure_code), day)
        if holder is None or entry is None:
            break
        payload = bare(old) | {"refiled_from": old.id}
        if (corrects := step.payload.get("corrects")) in became:
            payload["corrects"] = became[corrects]
        new = await file_change(
            local,
            plugin,
            entry,
            detected(old, old.kind, payload),
            id_community=old.id_community,
            day=day,
            at=at,
            source_event_id=None,
            region_of=_region_of(holder),
            context={"reason": "refiled", "from": holder.id},
        )
        if new is None:
            break
        touched.append(new[0])
        became[old.id] = new[1]
        old.payload_json = {
            **(old.payload_json or {}),
            "refiled": {
                "into": new[0],
                "change": new[1],
                "by": ENGINE_ACTOR,
                "at": at.isoformat(),
            },
        }
        await local.flush()
    return touched
