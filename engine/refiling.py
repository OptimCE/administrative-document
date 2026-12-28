"""« Corriger et renvoyer »: a refused (or lapsed) procedure's changes, filed
again.

What is filed again must be true twice: of the CRM, which may have moved or
taken back a step since it was refused, and of what the GRD has, where every
entry and exit of a meter must still follow the one before it.

- a step is read on its OWN day, not on today's: an entry to come, or a stay
  that is over, is filed again like any other;
- a corrected step goes whole, its take-back with its new day
  (``lifecycle.with_halves``): it is still so when the new day is. The GRD
  refused the first step too: its new day goes alone (``_never_had``);
- a step the CRM took back since is gone (``steps.LEFT_THE_CRM``), and so is
  one that no longer fits between the others the GRD has or will have
  (``steps.misfits``), or would tell it nothing there (``_useless``: the exit
  of an entry refused too, before that one is filed again);
- the steps after it the GRD was told nothing of come along: the exit of a
  refused entry is excluded with it, or skipped when the CRM announces it.
"""

from __future__ import annotations

import datetime
from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from engine.contracts import RegulatorPlugin
from engine.effects import is_tracked
from engine.events import INVERSE, DetectedChange
from engine.filing import RegionOf, file_change
from engine.lifecycle import with_halves
from engine.steps import (
    ADDITION_REFUSED,
    CHANGES_NOTHING,
    ENDS,
    LEFT_THE_CRM,
    OUT_OF_CORRECTION,
    Step,
    adds_nothing,
    correction_of,
    in_order,
    misfits,
    moves,
    own_day,
    steps_of,
    takes_back,
    tells_nothing,
)
from ports.crm_engine import EngineCrmRead
from shared.const import ChangeStatus, ChangeSubjectType, ProcedureStatus
from shared.models.local_models import ChangeModel, DossierModel

#: What a change filed again does not keep: its own history.
_NOT_REFILED = frozenset(
    {
        "announced_again",
        "announced_for",
        "baseline",
        "correction_id",
        "correction_last",
        "corrects",
        "deferral_carried",
        "deferred",
        "ends",
        "episode",
        "excluded",
        "goes_on_over",
        "left_the_crm",
        "refiled",
        "refiled_from",
        "superseded_by",
        "takes_back",
    }
)

_REFILES = {
    int(ProcedureStatus.REFUSED): int(ChangeStatus.REFUSED),
    int(ProcedureStatus.LAPSED): int(ChangeStatus.ATTACHED),
}


class NotRefilableError(Exception):
    """No procedure of the family takes the change any more."""


async def refilable(
    local: AsyncSession, dossier: DossierModel, changes: Sequence[ChangeModel]
) -> list[ChangeModel]:
    """A refused procedure's refused changes, or a lapsed one's still
    attached, about a subject the core tracks, not refiled yet, and still a
    step of the meter."""
    wanted = _REFILES.get(dossier.status)
    offered = [
        c
        for c in changes
        if c.status == wanted and is_tracked(c) and not (c.payload_json or {}).get("refiled")
    ]
    left: set[int] = set()
    for change in offered:
        if (change.payload_json or {}).get(LEFT_THE_CRM) is not None:
            left |= set(with_halves(change, offered))
    offered = [c for c in offered if c.id not in left]
    out: set[int] = set()
    for ean in {c.subject_ref for c in offered if _is_meter(c)}:
        mine = [c for c in offered if _is_meter(c) and c.subject_ref == ean]
        steps = await _steps(local, mine[0])
        out |= {c.id for c in mine if _never_had(c, steps)}
        mine = [c for c in mine if c.id not in out]
        while mine:
            wrong = misfits(steps, {c.id for c in mine})
            gone = {i for c in mine if c.id in wrong for i in with_halves(c, mine)}
            gone = gone or _useless(steps, {c.id for c in mine})
            if not gone:
                break
            out |= gone
            mine = [c for c in mine if c.id not in gone]
    return [c for c in offered if c.id not in out]


def _useless(steps: Sequence[Step], added: Collection[int]) -> set[int]:
    """Of the steps ``added`` (by id) to those the GRD has or will have, one
    the tidying of a draft would exclude, with the new day it goes with
    (``engine.tidying._useless``)."""
    there = [s for s in steps if s.carried or s.id in added]
    if not in_order(there):
        return set()
    halves: set[int] = set()
    for back in (s for s in there if s.id in added and s.takes_back is not None):
        pair = {back.id} | {
            s.id for s in there if s.id in added and s.payload.get("corrects") == back.id
        }
        if tells_nothing(back, steps, without=pair, added=added):
            return pair
        halves |= pair
    for step in there:
        if step.id not in added or step.id in halves:
            continue
        others = [s for s in there if s.id != step.id]
        if adds_nothing(step, others, steps):
            return {step.id}
    return set()


def _never_had(change: ChangeModel, steps: Sequence[Step]) -> bool:
    """Would it tell the GRD of a step it does not have? The take-back of one
    refused too: there is nothing to take back, its new day goes alone. That of
    one a step of the meter ``ENDS`` since: that step says it. Or that refused
    step itself, which the CRM has on its new day, and offers there."""
    held = {s.id for s in steps if s.held}
    if (taken := takes_back(change)) is not None:
        own = moves([s for s in steps if s.carried])  # not one taken back in turn
        return taken not in held or taken in {s.payload.get(ENDS) for s in own}
    backs = {s.id for s in steps if s.takes_back == change.id}
    moved = [s for s in steps if s.payload.get("corrects") in backs]
    return bool(moved) and moved[-1].payload.get(LEFT_THE_CRM) is None


def whole(chosen: Sequence[ChangeModel], offered: Sequence[ChangeModel]) -> list[ChangeModel]:
    """The chosen changes, each with the other half of its corrected step."""
    found: dict[int, ChangeModel] = {}
    for change in chosen:
        found |= with_halves(change, offered)
    return [found[i] for i in sorted(found)]


async def still_so(
    crm: EngineCrmRead,
    dossier: DossierModel,
    changes: Sequence[ChangeModel],
    *,
    today: datetime.date,
) -> dict[int, bool]:
    """Does the CRM still say what each change says, on the change's own day?
    An entry: the meter is in the operation. An exit: it is not. The key: it
    is the operation's, today. A take-back alone (its record deleted): the step
    it takes back is no more."""
    operation = dossier.id_sharing_operation
    if operation is None:
        return {}
    meters = [c for c in changes if _is_meter(c)]
    asked: dict[datetime.date, set[str]] = {}
    for change in meters:
        day = _day_of(change) or today
        for on in (day, day - datetime.timedelta(days=1)):
            asked.setdefault(on, set()).add(change.subject_ref)
    there = {
        on: await crm.meters_in_operation(dossier.id_community, operation, sorted(eans), on=on)
        for on, eans in asked.items()
    }

    def says(change: ChangeModel) -> bool:
        day = _day_of(change) or today
        on, before = (
            change.subject_ref in there[d] for d in (day, day - datetime.timedelta(days=1))
        )
        enters = Step(change, None).enters
        if _takes_back(change):  # its step, an exit or an entry, is no more
            return (on or not before) if enters else (before or not on)
        return on if enters else not on

    key = None
    if len(meters) < len(changes):
        key = await crm.current_key(dossier.id_community, operation, on=today)
    found: dict[int, bool] = {}
    for change in changes:
        if not _is_meter(change):
            found[change.id] = str(key) == change.subject_ref
            continue
        halves = list(with_halves(change, meters).values())
        moved = [c for c in halves if not _takes_back(c)]
        found[change.id] = all(says(c) for c in (moved or halves))
    return found


async def file_again(
    local: AsyncSession,
    crm: EngineCrmRead,
    plugin: RegulatorPlugin,
    family: str,
    chosen: Sequence[ChangeModel],
    *,
    id_dossier: int,
    at: datetime.datetime,
    today: datetime.date,
    actor: str,
    region_of: RegionOf,
) -> list[tuple[int, int]]:
    """Each chosen change filed as a new one (no source event, so UNIQUE never
    bites; ``refiled_from`` says where it comes from), through the same filing
    as an event, then the steps the GRD was not told that follow it. The old
    ones are marked ``refiled`` and stay as they were, history. Returns
    (procedure, change) of each new one."""
    filed: list[tuple[int, int]] = []
    became: dict[int, int] = {}

    async def file(change: DetectedChange, old: ChangeModel | None, *, follows: bool) -> None:
        entry = next(
            (
                e
                for e in plugin.catalogue().handling(change.kind, today)
                if e.definition.family == family
            ),
            None,
        )
        if entry is None:
            raise NotRefilableError(change.kind)
        new = await file_change(
            local,
            plugin,
            entry,
            change,
            id_community=chosen[0].id_community,
            day=today,
            at=at,
            source_event_id=None,
            region_of=region_of,
            context={"reason": "refiled", "from": id_dossier},
            follows=follows,
        )
        if new is None:
            raise NotRefilableError(change.kind)
        filed.append(new)
        if old is not None:
            became[old.id] = new[1]
            old.payload_json = {
                **(old.payload_json or {}),
                "refiled": {"into": new[0], "change": new[1], "by": actor, "at": at.isoformat()},
            }
            await local.flush()

    for change in chosen:
        payload = bare(change)
        if (corrects := (change.payload_json or {}).get("corrects")) in became:
            payload["corrects"] = became[corrects]
        payload |= {"refiled_from": change.id}
        await file(detected(change, change.kind, payload), change, follows=False)
    for change in chosen:
        if _is_meter(change) and not _takes_back(change):
            for kind, day, old in await _untold_after(local, crm, change, today=today):
                payload = bare(old or change)
                payload |= {"effective_date": day.isoformat()}
                payload |= {"refiled_from": old.id} if old is not None else {}
                await file(detected(change, kind, payload), old, follows=True)
    return filed


async def _untold_after(
    local: AsyncSession, crm: EngineCrmRead, change: ChangeModel, *, today: datetime.date
) -> list[tuple[str, datetime.date, ChangeModel | None]]:
    """The CRM's steps after ``change``, up to the first one the GRD has, will
    have, or that a person or a procedure of its own answers for: each with the
    change excluded along with the refusal, when there is one."""
    day = _day_of(change) or today  # an answer to the baseline has no day: in already
    if change.id_sharing_operation is None:
        return []
    steps = await _steps(local, change)
    meter = (change.id_community, change.id_sharing_operation, change.subject_ref)
    found: list[tuple[str, datetime.date, ChangeModel | None]] = []
    kind, inside, first = change.kind, Step(change, None).enters, own_day(change)
    while True:
        following = await (crm.leaving_on if inside else crm.entering_on)(*meter, since=day)
        if following is None or following <= day:
            return found
        kind, inside, day = INVERSE[kind], not inside, following
        if any(s.carried and first < s.day <= day.isoformat() for s in steps):
            return found
        there = [s for s in steps if s.day == day.isoformat() and s.never_told and s.kind == kind]
        along = [s for s in there if _went_with_a_refusal(s.change)]
        if there and not along:
            return found
        found.append((kind, day, along[-1].change if along else None))


def _went_with_a_refusal(change: ChangeModel) -> bool:
    excluded = (change.payload_json or {}).get("excluded") or {}
    return excluded.get("reason") in (ADDITION_REFUSED, CHANGES_NOTHING)


async def _steps(local: AsyncSession, change: ChangeModel) -> list[Step]:
    return await steps_of(
        local, change.id_community, change.id_sharing_operation, change.subject_ref
    )


def bare(change: ChangeModel) -> dict[str, Any]:
    """What the change says of itself. It is no event of the correction it came
    from, which is complete: only which take-backs go together is kept of it
    (``lifecycle.with_halves``)."""
    held = change.payload_json or {}
    payload = {k: v for k, v in held.items() if k not in _NOT_REFILED}
    if (correction := correction_of(held)) is not None:
        payload[OUT_OF_CORRECTION] = correction
    return payload


def detected(change: ChangeModel, kind: str, payload: dict[str, Any]) -> DetectedChange:
    return DetectedChange(
        kind=kind,
        subject_type=ChangeSubjectType(change.subject_type),
        subject_ref=change.subject_ref,
        id_sharing_operation=change.id_sharing_operation,
        payload=payload,
    )


def _is_meter(change: ChangeModel) -> bool:
    return change.subject_type == int(ChangeSubjectType.METER)


def _takes_back(change: ChangeModel) -> bool:
    return (change.payload_json or {}).get("takes_back") is not None


def _day_of(change: ChangeModel) -> datetime.date | None:
    day = own_day(change)
    return datetime.date.fromisoformat(day) if day else None
