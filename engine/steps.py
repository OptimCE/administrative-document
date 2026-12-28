"""A meter's steps as the GRD has them.

The CRM announces a meter's entries and exits, one step a day; the annexe files
each in a procedure. What became of it there says whether the GRD holds the
step, will hold it, or never heard of it, and that is what everything filed
after it is read against: the next event (``engine.routing``), what a refusal
takes along (``engine.lifecycle``), a step filed again (``api.admin``).

A step is told by its day, the one the core announced, or the one the CRM had
when the baseline's photo found it (``PHOTO_DAY``). One without a day was
announced before every dated one (``leads``): the baseline's record of a meter
whose day the photo did not say, or an event of an older core. Reads only.

What the photo found is a step of the meter from that moment on, ``PENDING``
until a manager says what the GRD knows of it. Until then it is read as one the
GRD has: what the core announces next is filed against it, and the answer
changes that one step only (``engine.baseline``).
"""

from __future__ import annotations

import collections
import dataclasses
import datetime
import itertools
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.contracts import REMOVAL_KINDS
from engine.events import INVERSE
from shared.const import ChangeStatus, ChangeSubjectType, ProcedureStatus
from shared.models.local_models import (
    ChangeModel,
    DossierModel,
    ModuleActivationModel,
    ProcessedEventModel,
)

METER_ADDITIONS = ("meter_added", "installation_added")

OPEN = (int(ProcedureStatus.DRAFT), int(ProcedureStatus.READY))
# A procedure still carrying its changes: open, or sent and not yet decided.
LIVE_STATUSES = (*OPEN, int(ProcedureStatus.SENT))

#: On a step the baseline's photo found: its day in the CRM, on which the core
#: takes it back. The step itself is told without one, unless the manager gave it.
PHOTO_DAY = "photo_day"

#: On a step the GRD was never told: the correction by which the CRM took it
#: back (its day moved, its record deleted). It is a step of the meter no more.
LEFT_THE_CRM = "left_the_crm"

#: On the last step filed about a meter: the days of the comebacks the CRM
#: announced since, which told the GRD nothing (it has the meter all along). The
#: CRM keeps a record of its own from each of these days.
GOES_ON_OVER = "goes_on_over"

#: On a change filed again: the correction the first one came from.
OUT_OF_CORRECTION = "out_of_correction"

#: On a step of the meter's own: the inverse one of that day it ends, which the
#: CRM deleted and the GRD may well keep. Without it, two such steps on one day
#: are one and its take-back (those filed before ``takes_back`` do not say).
ENDS = "ends"

#: On a take-back read against what the GRD has: the day the CRM gave it.
ANNOUNCED_FOR = "announced_for"


#: Why the engine excluded a step waiting in a draft (``engine.tidying``): the
#: exit of a refused entry; anything else that changes nothing for the GRD.
ADDITION_REFUSED = "addition_refused"
CHANGES_NOTHING = "changes_nothing"


def correction_of(payload: Mapping[str, Any]) -> str | None:
    """crm-backend's ``correction_id``: the same on every event of ONE
    correction of what it had announced (the steps taken back, then the steps
    announced again). Absent from ordinary events and from an older core."""
    value = payload.get("correction_id")
    return str(value) if value not in (None, "") else None


def more_to_come(payload: Mapping[str, Any]) -> bool:
    """Do other events of the same correction follow in this operation?
    crm-backend says it on each (``correction_last``: false until the last
    one). The meter is midway until then: what is written of it tells of a
    membership nobody decided. An ordinary event, or one of a crm-backend that
    does not say, is complete in itself."""
    return correction_of(payload) is not None and payload.get("correction_last") is False


def ends_a_correction(payload: Mapping[str, Any]) -> bool:
    """Is it the last event of its correction in this operation?"""
    return correction_of(payload) is not None and payload.get("correction_last") is True


def in_operation(correction: str, operation: int | None) -> str:
    """How ``processed_event.ends_correction`` names a correction's end there."""
    return f"{correction}:{operation or 0}"


async def mid_correction(local: AsyncSession, id_community: int, subject_ref: str) -> bool:
    """Is a correction of the meter midway, in one of its operations: more was
    said to come, and its last event was not handled? That one decides, and
    tells the core."""
    rows = await local.execute(
        select(ChangeModel.id_sharing_operation, ChangeModel.payload_json).where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_type == int(ChangeSubjectType.METER),
            ChangeModel.subject_ref == subject_ref,
        )
    )
    begun = {
        in_operation(str(correction_of(payload)), operation)
        for operation, payload in rows.tuples()
        if payload and more_to_come(payload)
    }
    if not begun:
        return False
    over = await local.scalars(
        select(ProcessedEventModel.ends_correction).where(
            ProcessedEventModel.id_community == id_community,
            ProcessedEventModel.ends_correction.in_(begun),
        )
    )
    return bool(begun - {str(end) for end in over})


@dataclass(frozen=True)
class Step:
    """An entry or an exit filed about the meter, and its procedure's status."""

    change: ChangeModel
    holder: int | None
    #: The take-back of a step the GRD has no more (refused, lapsed since).
    void: bool = False
    #: When the core said it, where ``detected_at`` does not (``steps_of``).
    said: datetime.datetime | None = None

    @property
    def spoken(self) -> tuple[datetime.datetime, int]:
        return self.said or self.change.detected_at, 0 if self.said else self.id

    @property
    def id(self) -> int:
        return self.change.id

    @property
    def kind(self) -> str:
        return self.change.kind

    @property
    def payload(self) -> Mapping[str, Any]:
        return self.change.payload_json or {}

    @property
    def day(self) -> str:
        return own_day(self.change)

    @property
    def enters(self) -> bool:
        return self.kind in METER_ADDITIONS

    @property
    def carried(self) -> bool:
        """Still on its way to the GRD, or in force?"""
        return not self.void and self._stands

    @property
    def takes_back(self) -> int | None:
        """The step the GRD has that this one takes back."""
        return takes_back(self.change)

    @property
    def waits(self) -> bool:
        """In an open draft, attached or deferred?"""
        return self._stands and self.holder in OPEN and not self.asked

    @property
    def sent(self) -> bool:
        """Did the GRD receive it, and refuse nothing of it since?"""
        return self._stands and not self.waits

    @property
    def asked(self) -> bool:
        """Found by the photo of a baseline nobody answered yet?"""
        return self.change.status == int(ChangeStatus.PENDING) and self.holder is not None

    @property
    def deferred(self) -> bool:
        return self.change.status == int(ChangeStatus.DEFERRED)

    @property
    def _stands(self) -> bool:
        return (
            self.change.status == int(ChangeStatus.APPLIED)
            or self.asked
            or (self.change.status == int(ChangeStatus.DEFERRED) and self.holder in OPEN)
            or (self.change.status == int(ChangeStatus.ATTACHED) and self.holder in LIVE_STATUSES)
        )

    @property
    def held(self) -> bool:
        """Does the GRD have it: sent, or in force?"""
        return self.carried and not self.waits

    @property
    def never_told(self) -> bool:
        """A step the GRD does not hold: a manager excluded it, the regulator
        refused it, or its procedure lapsed. One filed again since is not: its
        new row says what became of it."""
        return "refiled" not in self.payload and (
            self.change.status in (int(ChangeStatus.EXCLUDED), int(ChangeStatus.REFUSED))
            or (
                self.change.status == int(ChangeStatus.ATTACHED)
                and self.holder == int(ProcedureStatus.LAPSED)
            )
        )


def tidied(step: Step) -> bool:
    """Did the engine take it out of its draft, as telling the GRD nothing?"""
    excluded = step.payload.get("excluded") or {}
    return (
        step.change.status == int(ChangeStatus.EXCLUDED)
        and "refiled" not in step.payload
        and excluded.get("reason") in (ADDITION_REFUSED, CHANGES_NOTHING)
    )


def changed_nothing(step: Step) -> bool:
    """Did the engine leave it out only because it changed nothing for the GRD,
    where the meter's other steps were (no step refused, nor excluded)?"""
    why = step.payload.get("excluded") or {}
    return why.get("reason") == CHANGES_NOTHING and "answers" not in why


def takes_back(change: ChangeModel) -> int | None:
    """The step the GRD has that ``change`` takes back."""
    value = str((change.payload_json or {}).get("takes_back") or "")
    return int(value) if value.isdigit() else None


def place_of(change: ChangeModel) -> int:
    """Where a step stands in the meter's sequence: where it was filed, or
    where it was announced again (``announced_again``): one a correction took
    back and announced again unchanged, or one the GRD keeps because its
    correction was refused."""
    again = (change.payload_json or {}).get("announced_again")
    return int(again) if isinstance(again, int) else change.id


def announced_as(change: ChangeModel) -> int | None:
    """The change ``change``, taken back in its draft, was announced again as,
    on its day or another one."""
    marker = (change.payload_json or {}).get("taken_back")
    after = marker.get("answered_by") if isinstance(marker, Mapping) else None
    return after if isinstance(after, int) else None


def own_day(change: ChangeModel) -> str:
    payload = change.payload_json or {}
    return str(payload.get(PHOTO_DAY) or payload.get("effective_date") or "")[:10]


def on_day(day: str) -> ColumnElement[bool]:
    """``own_day`` is ``day``, asked of the database."""
    payload = ChangeModel.payload_json
    said = func.coalesce(payload[PHOTO_DAY].astext, payload["effective_date"].astext)
    return said.startswith(day)


async def steps_of(
    local: AsyncSession, id_community: int, operation: int | None, subject_ref: str
) -> list[Step]:
    """Every entry and exit filed about the meter in the operation, in order."""
    found = await local.execute(
        select(ChangeModel, DossierModel.status)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_sharing_operation == operation,
            ChangeModel.subject_type == int(ChangeSubjectType.METER),
            ChangeModel.subject_ref == subject_ref,
            ChangeModel.kind.in_([*METER_ADDITIONS, *REMOVAL_KINDS]),
        )
        .order_by(ChangeModel.id)
    )
    steps = [Step(change, holder) for change, holder in found.tuples()]
    gone = {s.id for s in steps if not s.carried}
    steps = [dataclasses.replace(s, void=True) if s.takes_back in gone else s for s in steps]
    if all(s.day for s in steps):
        return steps
    said = await _when_said(local, id_community, steps)
    return [dataclasses.replace(s, said=said.get(s.id)) for s in steps]


async def _when_said(
    local: AsyncSession, id_community: int, steps: Sequence[Step]
) -> dict[int, datetime.datetime]:
    """When the core said the steps whose own ``detected_at`` is another
    moment, by id: what the baseline says of a meter is its photo's, taken when
    the period opened, however late a manager confirms it; a step filed again
    is the one it comes from."""
    by_id = {s.id: s for s in steps}
    origins: dict[int, Step] = {}
    for step in steps:
        origin = step
        while (before := by_id.get(origin.payload.get("refiled_from") or 0)) is not None:
            origin = before
        origins[step.id] = origin
    periods = {i: _period(s) for i, s in origins.items()}
    rows = await local.execute(
        select(ModuleActivationModel.id, ModuleActivationModel.enabled_at).where(
            ModuleActivationModel.id_community == id_community,
            ModuleActivationModel.id.in_({p for p in periods.values() if p is not None}),
        )
    )
    opened = dict(rows.tuples().all())
    return {
        i: opened.get(periods[i] or 0, origin.change.detected_at)
        for i, origin in origins.items()
        if periods[i] is not None or origin.id != i
    }


def _period(step: Step) -> int | None:
    """The activation period whose baseline speaks in ``step``, if one does."""
    marker = step.payload.get("baseline")
    period = marker.get("period") if isinstance(marker, Mapping) else None
    return period if isinstance(period, int) else None


def leads(step: Step, steps: Sequence[Step]) -> bool:
    """Does ``step``, which has no day, stand before every dated one of
    ``steps``? The core said it before them. Otherwise nobody knows its place:
    the module was off, the meter came back meanwhile, and the photo of the new
    period finds in it a meter whose exit was filed in the period before."""
    return all(step.spoken < s.spoken for s in steps if s.day)


def _found_anew(step: Step, steps: Sequence[Step]) -> bool:
    """Did the photo of a later period find the meter where ``steps`` filed
    before it do not have it: on a day before one of theirs? What undid that one
    happened while the module was off. (A photo of an older version wrote its
    steps later: they are older than what was said since.)"""
    if PHOTO_DAY not in step.payload:
        return False
    filed = [s for s in steps if s.day and s.id < step.id and s.spoken < step.spoken]
    return any(s.day >= step.day for s in filed)


def in_order(steps: Sequence[Step]) -> bool:
    """Is the place of each of these steps of a meter known?"""
    return all(leads(s, steps) for s in steps if not s.day) and not any(
        _found_anew(s, steps) for s in steps
    )


def moves(steps: Sequence[Step]) -> list[Step]:
    """``steps`` without the take-backs, and without what they take back: where
    the CRM has the meter come and go. A take-back is no step of its own."""
    struck = {s.takes_back for s in steps if s.takes_back is not None}
    return [s for s in steps if s.takes_back is None and s.id not in struck]


def since_photo(steps: Sequence[Step]) -> list[Step]:
    """Those that say where the meter is now. What was said before the photo of
    a later period found it there (``leads``, ``_found_anew``) is over."""
    photos = [s.spoken for s in steps if not s.day and not leads(s, steps)]
    if photos:
        steps = [s for s in steps if s.spoken >= max(photos)]
    anew = max((s.id for s in steps if _found_anew(s, steps)), default=0)
    return [s for s in steps if s.id >= anew]


def _net(live: Sequence[Step]) -> list[tuple[str, list[str]]]:
    """The steps by day: (day, kinds). None on a day whose steps cancel each
    other (one, and its take-back), both on that of an entry and the exit that
    ``ENDS`` it, in the order filed."""
    held: dict[str, list[Step]] = collections.defaultdict(list)
    for step in live:
        if step.day:
            held[step.day].append(step)
    net: list[tuple[str, list[str]]] = []
    for on in sorted(held):
        (kind, count), *others = collections.Counter(s.kind for s in held[on]).most_common()
        if others and others[0][1] == count:
            own = {s.id: s for s in moves(held[on])}
            ended = any(s.payload.get(ENDS) in own for s in own.values())
            net.append((on, [s.kind for s in own.values()] if ended else []))
        else:
            net.append((on, [kind]))
    return net


def standing_before(day: str, live: Sequence[Step]) -> tuple[str, str] | None:
    """The last step the GRD has, or will have, of the meter before ``day``:
    (its day, its kind). A step and its take-back cancel each other."""
    before = [(on, kinds[-1]) for on, kinds in _net(live) if on < day and kinds]
    return before[-1] if before else None


def standing_on(day: str, live: Sequence[Step]) -> tuple[str, str] | None:
    """The same on ``day`` itself, its own steps included."""
    until = [(on, kinds[-1]) for on, kinds in _net(live) if on <= day and kinds]
    return until[-1] if until else None


def _where(
    standing: tuple[str, str] | None, live: Sequence[Step], steps: Sequence[Step]
) -> bool | None:
    """Is the meter in, for the GRD? With nothing told before, it is where its
    very first step found it, told or not: in before an exit, out before an
    entry. None: no step says."""
    if standing is not None:
        return standing[1] in METER_ADDITIONS
    undated = [s for s in live if not s.day]  # the baseline's, or an older core's
    if undated:
        return undated[-1].enters
    own = [s for s in steps if s.takes_back is None and (s.day or leads(s, steps))]
    return not min(own, key=lambda s: (s.day, s.id)).enters if own else None


def in_before(day: str, live: Sequence[Step], steps: Sequence[Step]) -> bool | None:
    """Is the meter in just before ``day``, by the steps ``live``?"""
    return _where(standing_before(day, live), live, steps)


def in_on(day: str, live: Sequence[Step], steps: Sequence[Step]) -> bool | None:
    """Is it in on ``day``, its own steps included?"""
    return _where(standing_on(day, live), live, steps)


def adds_nothing(step: Step, others: Sequence[Step], steps: Sequence[Step]) -> bool:
    """Is the meter where ``step`` puts it already, by the steps ``others``:
    just before its day, and on that day (an entry the GRD kept there is one
    more for the exit to end)? The exit of a deleted meter ends its comeback
    too, still to come, that ``others`` has."""
    return (
        in_before(step.day, others, steps) is step.enters
        and in_on(step.day, others, steps) is step.enters
        and not any(_deletes(step, s) for s in moves(others))
    )


def _deletes(step: Step, other: Step) -> bool:
    before = place_of(other.change) < place_of(step.change)
    deleted = step.payload.get("reason") == "meter_deleted"
    return deleted and other.enters and before and other.day > step.day


def tells_nothing(
    back: Step,
    steps: Sequence[Step],
    *,
    without: Collection[int] = (),
    added: Collection[int] = (),
) -> bool:
    """Would the take-back ``back`` tell the GRD nothing? The step it takes back
    changed nothing for it (the entry of a meter already in, the exit of one
    that never came), and the meter is there all the same without that step.
    ``without``: steps not to count. ``added``: some to count as carried."""
    taken = next((s for s in steps if s.id == back.takes_back), None)
    if taken is None or not taken.held:
        return False
    held = [s for s in steps if s.held and s.id != taken.id]
    if in_before(taken.day, held, steps) is not taken.enters:
        return False
    apart = {back.id, taken.id, *without}
    rest = [s for s in steps if (s.carried or s.id in added) and s.id not in apart]
    return in_on(taken.day, rest, steps) is taken.enters


def half_of(back: Step, steps: Sequence[Step]) -> Step | None:
    """The new day of the step ``back`` takes back, waiting beside it."""
    return next((s for s in steps if s.waits and s.payload.get("corrects") == back.id), None)


def waits_for(step: Step, steps: Sequence[Step]) -> int | None:
    """The deferred step that ``step``, in an open draft, is to wait with: as
    long as what is deferred is not notified, ``step`` tells the GRD nothing
    (the comeback of a meter whose exit waits, the exit of one whose entry
    does). The two halves of a corrected step wait together. None: it is
    notified without them."""
    if not step.day or step.void:
        return None
    back = next((s for s in steps if s.id == step.payload.get("corrects") and s.waits), None)
    if back is not None:
        return back.id if back.deferred else None
    waiting = [s for s in steps if s.waits and s.deferred and s.id != step.id]
    before = [s for s in waiting if s.day <= step.day]
    if not before:
        return None
    apart = {s.id for s in waiting}
    if step.takes_back is not None:
        half = half_of(step, steps)
        useless = tells_nothing(step, steps, without=apart | ({half.id} if half else set()))
    else:
        told = [s for s in steps if s.carried and s.id not in {step.id, *apart}]
        useless = adds_nothing(step, told, steps)
    return max(before, key=lambda s: (s.day, s.id)).id if useless else None


def misfits(steps: Sequence[Step], added: Collection[int]) -> set[int]:
    """Of the steps ``added`` (by id) to those the GRD has or will have, the
    ones that do not fit there: an entry must follow an exit, and an exit an
    entry. A meter with a step whose place nobody knows (``leads``) says
    nothing."""
    there = [s for s in steps if s.carried or s.id in added]
    if not in_order(there):
        return set()
    net = _net(there)
    wrong: set[str] = set()
    standing = [("", s.enters) for s in there if not s.day][-1:]
    for on, kinds in net:
        told = [(on, kind in METER_ADDITIONS) for kind in kinds]
        # An entry the GRD kept, and the exit that ``ENDS`` it: that one ends
        # the entry before it just as well.
        again = len(told) > 1 and standing and standing[-1][1] is told[0][1]
        standing += told[1:] if again else told
    for (one, enters), (two, enters_too) in itertools.pairwise(standing):
        if enters == enters_too:
            wrong |= {on for on in ("", *(on for on, _kinds in net)) if one <= on <= two}
    # Those of one day in the order they are filed, the added ones last. The
    # take-back of an entry and the meter's own exit on that day go together.
    there.sort(key=lambda s: (s.day, s.id in added, s.id))
    wrong |= {
        one.day
        for one, two in itertools.pairwise(there)
        if one.day == two.day
        and one.enters == two.enters
        and (one.takes_back is None) == (two.takes_back is None)
    }
    return {s.id for s in there if s.id in added and s.day in wrong}


def held_instead(moved: Step, steps: Sequence[Step]) -> Step | None:
    """The step the GRD has in place of ``moved``: a step corrected, whose
    corrective (its take-back, and ``moved``, which ``corrects`` it) never
    reached the GRD. None when it holds none, or ``moved`` is on its way."""
    if not moved.never_told:
        return None
    back = next((s for s in steps if s.id == moved.payload.get("corrects")), None)
    if back is None or not back.never_told:
        return None
    there = [s for s in steps if s.held and s.day == back.day]
    last = there[-1] if there else None
    return last if last is not None and last.kind == INVERSE.get(back.kind) else None
