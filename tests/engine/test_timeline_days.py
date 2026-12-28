"""``engine.timeline`` against a day-by-day reading of the same facts, without a
database.

The engine works on intervals and on moves; here a case is told in facts, the
steps as the CRM announced them and where their procedures stand, and each day of
a short calendar is asked, one after the other, which entry has the meter: by
what is in force, by what has a date, and as everything is planned
(``Case.holder``). What each row should say is read off those days
(``Case.expected``). Nothing of the engine's is used for it, not even its moves:
``Case.moves`` only hands the engine the same facts.

Every sequence of 1 to 4 steps of one meter over one or two procedures, each in
each state it can be in, on a small grid of days before, on and after the effect
dates and today; then what a longer life brings (``FAMILIES``): three
procedures, two operations, a corrected step, a step taken back alone, an entry
deferred into another procedure, a step without a day.

For every case, from what the core held the day before, from an empty core, and
from a row an exit had already made leaving: each row's status, days and
procedure; the CRM's own records: each write turns active only the days of its
own row, and at the end none of an entry in force waits; never two rows of the
meter in statuses 2 to 5 on one day, on the way either; never a first day after
the last; planning again writes nothing; and what the CRM reads today is what is
in force.

``test_timeline.py`` follows meters along time through ``engine.effects``; the
real EXCLUDE and the real trigger are ``test_correction_matrix.py``'s.
``MATRIX=full`` runs every case; by default a fixed one in ``STRIDE`` does.
"""

from __future__ import annotations

import datetime
import inspect
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import chain, islice, pairwise, product
from types import ModuleType
from typing import Any

import pytest

from engine import timeline
from ports.crm_engine import Days, Episode, RowKey
from shared.const import RegulatoryStatus as Status
from tests.crm_reads import rank

D = datetime.date
ONE = datetime.timedelta(days=1)
TODAY = D(2026, 11, 20)
EAN = "541448800000000001"
#: The calendar: every day of the grid, a margin before and after.
DAYS = [TODAY + n * ONE for n in range(-9, 7)]
FIRST, LAST = DAYS[0], DAYS[-1]
OWN = (-3, -1, 0, 1, 3)
TRACKED = (Status.PENDING_GRD, Status.PENDING_REGULATOR, Status.AUTHORIZED, Status.ACTIVE)

FORCE, DATED, PLANNED = "in force", "dated", "planned"


# -- the facts ---------------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    """Where a procedure is, what an entry's row says of it while it is not in
    force, and its effect date (days from today)."""

    name: str
    stage: str  # waiting, sent, in force, dead
    says: Status | None = None
    effect: int | None = None
    old: bool = False  # in force before this engine


STATES = (
    State("draft", "waiting", Status.TO_NOTIFY),
    State("sent", "sent", Status.PENDING_GRD),
    State("at the regulator", "sent", Status.PENDING_REGULATOR),
    State("accepted", "sent", Status.AUTHORIZED),
    State("signed, passed", "sent", Status.AUTHORIZED, -1),
    State("signed", "sent", Status.AUTHORIZED, 1),
    State("in force", "in force", None, -1),
    State("in force today", "in force", None, 0),
    State("in force ahead", "in force", None, 1),
    State("in force before", "in force", None, -5, old=True),
    State("refused", "dead", Status.REFUSED),
    State("lapsed", "dead", Status.TO_NOTIFY),
)
#: The row a version before the annexe's records left in the core.
OLDER = State("older", "in force", None, -9, old=True)


@dataclass(frozen=True)
class Step:
    enters: bool
    own: int | None  # the CRM's day, from today; None: an older core gave none
    procedure: int
    operation: int = 1
    fate: str = ""  # "excluded" by a manager, or "deferred"
    filed_in: int | None = None  # an entry's first procedure, when it was deferred
    again: bool = False  # announced again, unchanged, by a correction
    undoes: int | None = None  # a take-back: which of the case's steps it takes back
    older: bool = False  # not a change: the row the core had


@dataclass(frozen=True)
class Case:
    given: tuple[Step, ...]
    states: tuple[State, ...]  # of each procedure

    def __str__(self) -> str:
        def one(s: Step) -> str:
            extra = [s.fate, "again" if s.again else ""]
            extra += [f"operation {s.operation}"] if s.operation != 1 else []
            extra += [f"filed in P{s.filed_in}"] if s.filed_in is not None else []
            day = f"{s.own:+d}" if s.own is not None else "some day"
            return " ".join(
                [f"{'in' if s.enters else 'out'} {day} (P{s.procedure})", *filter(None, extra)]
            )

        return ", ".join(map(one, self.given)) + " | " + ", ".join(s.name for s in self.states)

    @cached_property
    def steps(self) -> tuple[Step, ...]:
        """With the row the core already had, where an exit finds no entry."""
        older: dict[int, Step] = {}
        for i, step in enumerate(self.given):
            before = [s for s in self.given[:i] if s.operation == step.operation]
            if not step.enters and not any(s.enters and self.stage(s) != "dead" for s in before):
                older[step.operation] = Step(True, None, -1, step.operation, older=True)
        return (*older.values(), *self.given)

    def index(self, step: Step) -> int:
        """Two steps may read alike: each is told by where it stands."""
        return next(i for i, one in enumerate(self.steps) if one is step)

    # -- each step on its own
    def state(self, step: Step) -> State:
        return OLDER if step.older else self.states[step.procedure]

    def stage(self, step: Step) -> str:
        return {"excluded": "dead", "deferred": "waiting"}.get(step.fate, self.state(step).stage)

    def says(self, step: Step) -> Status | None:
        if step.fate:
            return Status.WITHDRAWN if step.fate == "excluded" else Status.TO_NOTIFY
        return self.state(step).says

    def ref(self, step: Step) -> str:
        return str(step.procedure + 1) if not step.older else "9"

    def place(self, step: Step) -> int:
        """Where it stands in the order the CRM announced the steps."""
        return self.index(step) + (len(self.steps) if step.again else 0)

    def day(self, step: Step, view: str) -> D | None:
        """The day it acts from, in this view of things. None: it does not."""
        own = TODAY + step.own * ONE if step.own is not None else None
        effect = self.state(step).effect
        stage = self.stage(step)
        if stage == "dead" or (stage != "in force" and view == FORCE):
            return None
        if stage != "waiting" and effect is not None:
            granted = TODAY + effect * ONE
            return granted if self.state(step).old or own is None else max(granted, own)
        return own if view == PLANNED else None

    def done(self, step: Step, on: D) -> bool:
        """In force, its day come: or put in force ahead of the effect date it
        takes effect with."""
        day, effect = self.day(step, FORCE), self.state(step).effect
        return day is not None and (day <= on or day == TODAY + (effect or 0) * ONE)

    # -- each day
    def holder(self, day: D, view: str, operation: int) -> Step | None:
        """The last step announced of those acting by then that says where the
        meter is."""
        rules = self.__dict__.setdefault("_rules", {})
        if (view, operation) not in rules:
            order = sorted((s for s in self.steps if s.operation == operation), key=self.place)
            acts = [(step, self.day(step, view)) for step in order]
            found: dict[D, Step | None] = {}
            for d in DAYS:
                word = self.last_word([(s, on) for s, on in acts if on is not None and on <= d])
                was = found.get(d - ONE)
                if (
                    word
                    and was
                    and word.enters
                    and was.enters
                    and self.place(was) > self.place(word)
                ):
                    word = was  # in all along: the same stay
                found[d] = word
            rules[view, operation] = found
        rule: Step | None = rules[view, operation][day]
        return rule

    def last_word(self, acts: list[tuple[Step, D]]) -> Step | None:
        """A step and its take-back are as if never told: the meter is where
        the last of the others puts it, or out. Said by the last step told when
        it says so, else by that one; by that one too when it came after the
        last step told, which had put the meter nowhere."""
        told = [s for s, _on in acts]
        backs = [s for s in told if s.undoes is not None]
        taken = [self.given[s.undoes] for s in backs if s.undoes is not None]
        plain = [(s, on) for s, on in acts if all(s is not t for t in (*backs, *taken))]
        inside = bool(plain) and plain[-1][0].enters
        if told and told[-1].enters == inside and not (plain and plain[-1][1] > acts[-1][1]):
            return told[-1]
        return plain[-1][0] if plain else None

    def days_of(self, entry: Step, view: str) -> list[D]:
        return [d for d in DAYS if self.holder(d, view, entry.operation) is entry]

    def is_in(self, day: D, view: str, operation: int) -> bool:
        holder = self.holder(day, view, operation)
        return holder is not None and holder.enters

    # -- rows
    def row(self, entry: Step) -> RowKey:
        """An entry's own row: the procedure it was first filed in, and its
        number among the meter's entries there. An old procedure has one row."""
        if entry.older:
            return (90 + entry.operation, 1, EAN, 1)
        origin = entry.procedure if entry.filed_in is None else entry.filed_in
        if self.state(entry).old:
            return (origin + 1, 1, EAN, 1)
        there = [
            s
            for s in self.given
            if s.enters and (s.procedure if s.filed_in is None else s.filed_in) == origin
        ]
        return (origin + 1, 1, EAN, next(i for i, s in enumerate(there) if s is entry) + 1)

    def found_by(self, exit_: Step) -> Step:
        """The entry an exit was filed against: the one of its own day, else the
        last one before it."""
        entries = [
            s
            for s in self.steps[: self.index(exit_)]
            if s.enters and s.operation == exit_.operation and self.stage(s) != "dead"
        ]
        same = [s for s in entries if s.own == exit_.own and not s.older]
        return (same or entries)[-1]

    # -- the same facts, for the engine
    def moves(self, on: D, rule: Any) -> list[list[Any]]:
        stands = {
            "dead": rule.Standing.NOTHING,
            "waiting": rule.Standing.WAITING,
            "sent": rule.Standing.SENT,
            "in force": rule.Standing.IN_FORCE,
        }
        by_operation: dict[int, list[Any]] = {}
        for step in self.steps:
            row = self.row(step if step.enters else self.found_by(step))
            by_operation.setdefault(step.operation, []).append(
                rule.Move(
                    change=self.index(step) + 1,
                    order=self.place(step),
                    entering=step.enters,
                    row=row,
                    standing=stands[self.stage(step)],
                    own=TODAY + step.own * ONE if step.own is not None else None,
                    day=self.day(step, DATED),
                    reached=self.done(step, on),
                    ref=self.ref(step),
                    shows=self.says(step),
                    history=self.state(step).old and not step.fate,
                    undoes=self.index(self.given[step.undoes]) + 1
                    if step.undoes is not None
                    else None,
                )
            )
        return list(by_operation.values())

    # -- what a row should say
    def named(self, entry: Step, ends: Step | None) -> str:
        """The procedure an ending row names: that of the exit that ends it.
        Where another entry takes over, the last exit announced between the two
        that had come by then, unless it was itself taken back on its day."""
        if ends is None:
            return self.ref(entry)
        if not ends.enters:
            return self.ref(ends)
        started, taken = self.day(entry, PLANNED) or FIRST, self.day(ends, PLANNED) or FIRST
        between = [
            s
            for s in self.steps
            if s.operation == entry.operation
            and self.place(entry) < self.place(s) <= self.place(ends)
            and (day := self.day(s, PLANNED)) is not None
            and day <= max(started, taken)
        ]
        for step in sorted(between, key=self.place, reverse=True):
            back = [s for s in between if s.enters and s.own == step.own]
            if not step.enters and not any(self.place(s) > self.place(step) for s in back):
                return self.ref(step)
        return self.ref(entry)

    def after(self, day: D, view: str, entry: Step) -> Step | None:
        return self.holder(day + ONE, view, entry.operation) if day < LAST else None

    def expected(self, entry: Step, before: Row | None, prior: Row | None) -> Row | None:
        """None: whatever the core held stays. An entry to come alone in the
        operation: its days beside another row are ``days_to_come``."""
        own, says, stage = self.ref(entry), self.says(entry), self.stage(entry)
        exits = [s for s in self.steps if not s.enters and self.found_by(s) is entry]
        exits = [s for s in exits if self.stage(s) != "dead" and self.place(s) > self.place(entry)]
        if stage == "dead":
            if says == Status.WITHDRAWN and before is None:
                return None
            return Row(says, None, None, own) if says is not None else None
        if stage != "in force":
            assert says is not None
            if says not in TRACKED or not exits:
                granted = self.day(entry, DATED) if says == Status.AUTHORIZED else None
                return Row(says, granted, None, own)
            dated = [(d, s) for s in exits if (d := self.day(s, DATED)) is not None]
            if not dated:
                return Row(Status.LEAVING, None, None, self.ref(max(exits, key=self.index)))
            day, by = min(dated, key=lambda d: d[0])
            never = (granted := self.day(entry, DATED)) is not None and day <= granted
            return Row(Status.LEAVING, None, None if never else day - ONE, self.ref(by))

        now, dated_days, planned = (self.days_of(entry, v) for v in (FORCE, DATED, PLANNED))
        if not now:
            begins = self.day(entry, FORCE)
            assert begins is not None
            instead = self.holder(begins, FORCE, entry.operation)
            return Row(Status.WITHDRAWN, None, None, self.named(entry, instead))
        first = now[0]
        if (
            now[-1] < LAST
            and (ends := self.after(now[-1], FORCE, entry))
            and self.done(ends, TODAY)
        ):
            return Row(Status.ENDED, first, now[-1], self.named(entry, ends))
        leaves: Step | None = None
        if dated_days and dated_days[-1] < LAST:
            leaves = self.after(dated_days[-1], DATED, entry)
        elif planned and planned[-1] < LAST:
            leaves = self.after(planned[-1], PLANNED, entry)
        elif not planned:
            leaves = self.holder(first, PLANNED, entry.operation)
        undated = [s for s in exits if self.day(s, PLANNED) is None]
        if not self.done(entry, TODAY):
            if not planned:
                return Row(Status.LEAVING, None, None, self.named(entry, leaves))
            last = planned[-1] if planned[-1] < LAST else None
            return Row(Status.AUTHORIZED, first, last, own)
        if leaves is None and undated:
            leaves = max(undated, key=self.index)
        if leaves is not None:
            granted = dated_days[-1] if dated_days and dated_days[-1] < LAST else None
            return Row(Status.LEAVING, first, granted, self.named(entry, leaves))
        if not self.state(entry).old:
            return Row(Status.ACTIVE, first, None, own)
        if before is None or before.status != Status.LEAVING:
            return None
        return Row(Status.ACTIVE, first, None, prior.ref if prior is not None else before.ref)

    def days_to_come(self, entry: Step) -> Row:
        """Beside another row of the meter: its planned days; aside when it has
        none, or when they have begun unsigned while the meter is still in by
        what is in force."""
        planned, says = self.days_of(entry, PLANNED), self.says(entry)
        assert says is not None
        unsigned = self.day(entry, DATED) is None
        held = self.is_in(TODAY, FORCE, entry.operation)
        if not planned or (unsigned and planned[0] <= TODAY and held):
            return Row(Status.LEAVING, None, None, self.ref(entry))
        last = planned[-1] if planned[-1] < LAST else None
        return Row(says, planned[0], last, self.ref(entry))

    def in_two_operations(self) -> bool:
        """A meter really in two operations at once: the core refuses it."""
        both = {s.operation for s in self.steps}
        return len(both) > 1 and any(
            all(self.is_in(d, view, o) for o in both) for d in DAYS for view in (FORCE, PLANNED)
        )


@dataclass(frozen=True)
class Row:
    status: Status
    start: D | None = None
    end: D | None = None
    ref: str | None = None


# -- the cases ---------------------------------------------------------------------------


def _plain() -> Iterator[Case]:
    for n in (1, 2, 3, 4):
        for enters in product((True, False), repeat=n):
            alternates = all(a != b for a, b in pairwise(enters))
            if n == 4 and not alternates:
                continue  # crm-backend's steps alternate; three of any kind are enough
            for rest in product((0, 1), repeat=n - 1):
                procedure = (0, *rest)
                for own in product(OWN, repeat=n):
                    steps = tuple(map(Step, enters, own, procedure))
                    for states in product(STATES, repeat=max(procedure) + 1):
                        yield Case(steps, states)
                        for i in range(n if alternates and n < 4 else 0):
                            one = replace(steps[i], fate="excluded")
                            yield Case((*steps[:i], one, *steps[i + 1 :]), states)


def _three_procedures() -> Iterator[Case]:
    for first in (True, False):
        for own in product(OWN, repeat=3):
            steps = tuple(Step(first == (i % 2 == 0), own[i], i) for i in range(3))
            for states in product(STATES, repeat=3):
                yield Case(steps, states)


def _two_operations() -> Iterator[Case]:
    """In one, then in the other from the day it leaves the first; and back."""
    for a, b, c in product(OWN, OWN, (None, *OWN)):
        steps = [Step(True, a, 0), Step(False, b, 1), Step(True, b, 2, operation=2)]
        if c is not None:
            steps += [Step(False, c, 2, operation=2), Step(True, c, 1)]
        for states in product(STATES, repeat=3):
            yield Case(tuple(steps), states)


def _corrected() -> Iterator[Case]:
    """The first of two steps moved: taken back on its day, announced on
    another, and the second announced again after it."""
    for first in (True, False):
        for a, b, moved in product(OWN, repeat=3):
            for of_second in (0, 2):
                steps = (
                    Step(first, a, 0),
                    Step(not first, b, of_second, again=True),
                    Step(not first, a, 1, undoes=0),
                    Step(first, moved, 1),
                )
                for states in product(STATES, repeat=max(of_second, 1) + 1):
                    yield Case(steps, states)


def _idle() -> Iterator[Case]:
    """A step that changed nothing for the GRD (told while the one before it
    waited, or nothing between the two), taken back in a third procedure."""
    for first in (True, False):
        for a, b, moved in product(OWN, OWN, (None, *OWN)):
            steps = [Step(first, a, 0), Step(first, b, 1), Step(not first, b, 2, undoes=1)]
            if moved is not None:
                steps.append(Step(first, moved, 2))
            for states in product(STATES, repeat=3):
                yield Case(tuple(steps), states)


def _taken_back() -> Iterator[Case]:
    """The second of two steps taken back on its day in a third procedure, the
    first one dated by the GRD before it, between the two, or after. Not that of
    a step refused or lapsed: the take-back then says nothing (``effects``)."""
    for first in (True, False):
        for a, b in product(OWN, repeat=2):
            steps = (Step(first, a, 0), Step(not first, b, 1), Step(first, b, 2, undoes=1))
            for states in product(STATES, repeat=3):
                if states[1].stage != "dead":
                    yield Case(steps, states)


def _deferred() -> Iterator[Case]:
    """An entry deferred in its draft, then released into another procedure."""
    for own in product(OWN, repeat=3):
        for i, start in ((2, True), (1, False), (0, True)):
            steps = [Step(start == (k % 2 == 0), own[k], 0) for k in range(3)]
            for states in product(STATES, repeat=2):
                waits = replace(steps[i], fate="deferred")
                moved = replace(steps[i], procedure=1, filed_in=0)
                # It waits on a draft; once that one is sent, it is in the next.
                for one in (waits, moved) if states[0].name == "draft" else (moved,):
                    yield Case(tuple(one if k == i else s for k, s in enumerate(steps)), states)


def _undated() -> Iterator[Case]:
    for n in (1, 2, 3):
        for first, i in product((True, False), range(n)):
            for own in product(OWN, repeat=n - 1):
                days: list[int | None] = [*own[:i], None, *own[i:]]
                for rest in product((0, 1), repeat=n - 1):
                    procedure = (0, *rest)
                    steps = tuple(
                        Step(first == (k % 2 == 0), days[k], procedure[k]) for k in range(n)
                    )
                    for states in product(STATES, repeat=max(procedure) + 1):
                        yield Case(steps, states)


#: Each with how many cases it has, recorded in the hand-over note.
FAMILIES: dict[str, tuple[Callable[[], Iterator[Case]], int]] = {
    "plain": (_plain, 2_083_440),
    "three procedures": (_three_procedures, 432_000),
    "two operations": (_two_operations, 259_200),
    "corrected": (_corrected, 468_000),
    "idle": (_idle, 518_400),
    "taken back": (_taken_back, 72_000),
    "deferred": (_deferred, 58_500),
    "undated": (_undated, 69_744),
}


# -- the core ----------------------------------------------------------------------------


class Core:
    """The meter's rows, and the days of its own records that still wait."""

    def __init__(self, case: Case, rows: dict[RowKey, Row], priors: dict[RowKey, Row]) -> None:
        self.rows, self.priors = dict(rows), priors
        self.waits: dict[int, set[D]] = {}
        for operation in dict.fromkeys(s.operation for s in case.steps):
            # What the CRM records: every step on its own day, whatever became
            # of its procedure or of its change.
            steps = [s for s in case.steps if s.operation == operation and s.own is not None]
            for day in DAYS:
                come = [s for s in steps if TODAY + (s.own or 0) * ONE <= day]
                if come and max(come, key=case.place).enters:
                    self.waits.setdefault(operation, set()).add(day)
        self.recorded = {operation: frozenset(days) for operation, days in self.waits.items()}

    def episodes(self, operations: dict[RowKey, int]) -> dict[RowKey, Episode]:
        return {
            key: Episode(
                id=i,
                id_sharing_operation=operations[key],
                subject_type=1,
                subject_ref=EAN,
                id_dossier_origin=key[0],
                regulatory_status=int(row.status),
                valid_from=row.start,
                valid_to=row.end,
                regulatory_ref=row.ref,
                episode_no=key[3],
            )
            for i, (key, row) in enumerate(self.rows.items(), start=1)
        }

    def waiting(self, operation: int) -> list[Days]:
        found: list[tuple[D, D]] = []
        for day in sorted(self.waits.get(operation, ())):
            if found and found[-1][1] == day - ONE:
                found[-1] = (found[-1][0], day)
            else:
                found.append((day, day))
        return [
            Days(first, last if last < LAST else None, self.since(first, operation))
            for first, last in found
        ]

    def since(self, day: D, operation: int) -> D:
        """The first day of the records' run ``day`` is in."""
        while day - ONE in self.recorded[operation]:
            day -= ONE
        return day

    def shown(self, operation: int, operations: dict[RowKey, int]) -> bool:
        """Is the meter in today, as the CRM reads its rows
        (``latestBySubject``)?"""
        for key, row in reversed(self.rows.items()):
            if operations[key] == operation and not rank(row.status, row.start, row.end, TODAY):
                return row.status in (Status.ACTIVE, Status.LEAVING)
        return False


def _overlap(rows: dict[Any, Row]) -> bool:
    days = [(r.start or D.min, r.end or D.max) for r in rows.values() if r.status in TRACKED]
    return any(a[0] <= b[1] and b[0] <= a[1] for i, a in enumerate(days) for b in days[i + 1 :])


def _before(case: Case) -> dict[RowKey, Row] | None:
    """The rows an older version left. None: a case it does not leave."""
    rows: dict[RowKey, Row] = {}
    for step in case.steps:
        day = case.day(step, FORCE)
        if day is None or not case.state(step).old or step.fate:
            continue
        key = case.row(step if step.enters else case.found_by(step))
        if step.enters:
            rows[key] = Row(Status.ACTIVE, day, None, case.ref(step))
        elif key in rows and rows[key].status == Status.ACTIVE:
            start = rows[key].start
            assert start is not None
            over = Row(Status.ENDED, start, day - ONE, case.ref(step))
            rows[key] = over if day > start else Row(Status.WITHDRAWN, start, None, case.ref(step))
    return None if _overlap(rows) else rows


def _left_leaving(case: Case, rows: dict[RowKey, Row]) -> dict[RowKey, Row]:
    """The same once a sync saw an exit still to come of each: leaving, naming
    the exit's procedure."""
    return {
        key: replace(row, status=Status.LEAVING, ref="7") if row.status == Status.ACTIVE else row
        for key, row in rows.items()
    }


# -- the check ---------------------------------------------------------------------------


def _settle(case: Case, core: Core, on: D, rule: Any, faults: list[str]) -> None:
    """Plan and write until nothing is left to, as ``effects.sync`` does."""
    operations = {case.row(s if s.enters else case.found_by(s)): s.operation for s in case.steps}
    priors = {
        k: rule.RowState(status=r.status, valid_from=r.start, valid_to=r.end, ref=r.ref)
        for k, r in core.priors.items()
    }
    twice = case.in_two_operations()
    aside: dict[RowKey, tuple[Row | None, list[Row]]] = {}
    for _pass in range(4):
        moves = case.moves(on, rule)
        records = [core.waiting(o) for o in dict.fromkeys(s.operation for s in case.steps)]
        states = rule.rows_of(moves, core.episodes(operations), priors, on=on, waiting=records)
        writes = {
            k: Row(Status(s.status), s.valid_from, s.valid_to, s.ref)
            for k, s in states.items()
            if s is not None
        }
        writes = {k: r for k, r in writes.items() if r != core.rows.get(k)}
        if not writes:
            return
        for key, row in writes.items():
            if row.start and row.end and row.start > row.end:
                faults.append(f"{on}: {key} ends before it begins: {row}")
            if row.status == Status.ACTIVE and row.start is not None:
                _activate(case, core, key, row, on, faults)
        for key in aside.keys() & writes.keys():
            was, active = aside[key]
            if was is None or not any(_overlap({0: was, 1: a}) for a in active):
                faults.append(f"{on}: {key} written aside for nothing")
        active = [r for r in writes.values() if r.status == Status.ACTIVE and r.start]
        aside = {
            k: (core.rows.get(k), active)
            for k, r in writes.items()
            if r.status == Status.LEAVING and r.start is None
        }
        core.rows.update(writes)
        if _overlap(core.rows) and not twice:
            faults.append(f"{on}: two rows on one day: {core.rows}")
    faults.append(f"{on}: never settles: {core.rows}")


def _activate(case: Case, core: Core, key: RowKey, row: Row, on: D, faults: list[str]) -> None:
    """The CRM's trigger: the waiting days of an ACTIVE row turn active, up to
    the first day out. They must be days of this row's own stay, as planned: not
    those of an entry still to come, nor days the meter is planned out."""
    entry = next(s for s in reversed(case.steps) if s.enters and case.row(s) == key)
    waits, recorded = (d.get(entry.operation, set()) for d in (core.waits, core.recorded))
    covered = sorted(d for d in recorded if (row.start or FIRST) <= d <= (row.end or LAST))
    gap = next((b for a, b in pairwise(covered) if b != a + ONE), None)
    turned = {d for d in waits.intersection(covered) if gap is None or d < gap}
    waits -= turned
    has = case.days_of(entry, FORCE)
    ends = case.after(has[-1], FORCE, entry) if has else None
    over = ends is not None and case.done(ends, on)
    for day in sorted(turned):
        if day in has and (over or day < on):
            continue  # had, whatever is planned
        began = _began(case, day, entry.operation)
        if began is None or began > (row.start or FIRST):
            faults.append(f"{on}: {key} written {row}: {day} is not one of its days")


def _began(case: Case, day: D, operation: int) -> D | None:
    """The first day of the time the meter is planned in, without a break, that
    ``day`` is in."""
    if not case.is_in(day, PLANNED, operation):
        return None
    while day > FIRST and case.is_in(day - ONE, PLANNED, operation):
        day -= ONE
    return day


def check(case: Case, rule: Any = timeline) -> list[str]:
    before = _before(case)
    if before is None:
        return []
    faults: list[str] = []
    followed, at_once = Core(case, before, {}), Core(case, before, {})
    _settle(case, followed, TODAY - ONE, rule, faults)
    _settle(case, followed, TODAY, rule, faults)
    _settle(case, at_once, TODAY, rule, faults)
    faults += _read(case, followed, before, "") + _read(case, at_once, before, "at once: ")
    if any(row.status == Status.ACTIVE for row in before.values()):
        found = {k: r for k, r in before.items() if r.status == Status.ACTIVE}
        leaving = _left_leaving(case, before)
        for priors in ({k: replace(r, ref="8") for k, r in found.items()}, {}):
            core = Core(case, leaving, priors)
            _settle(case, core, TODAY, rule, faults)
            faults += _read(case, core, leaving, "once leaving: ")
    return faults


def _read(case: Case, core: Core, before: dict[RowKey, Row], how: str) -> list[str]:
    faults = []
    operations = {case.row(s): s.operation for s in case.steps if s.enters}
    for key in operations:
        got = core.rows.get(key)
        entries = [s for s in case.steps if s.enters and case.row(s) == key]
        alive = [s for s in entries if case.stage(s) != "dead"]
        entry = max(alive or entries, key=case.place)
        old_exits = [
            s
            for s in case.steps
            if not s.enters
            and case.state(s).old
            and not s.fate
            and case.row(case.found_by(s)) == key
        ]
        closed = any(case.place(s) > case.place(entry) for s in old_exits)
        wants = None if closed else case.expected(entry, before.get(key), core.priors.get(key))
        if wants is None:
            if got != before.get(key):
                faults.append(f"{how}{key} was {before.get(key)}, reads {got}")
            continue
        others = [r for k, r in core.rows.items() if k != key and r.status in TRACKED]
        coming = case.stage(entry) != "in force" and wants.status in TRACKED
        beside = case.days_to_come(entry) if coming else wants
        if got != beside and (got != wants or (coming and others)):
            faults.append(f"{how}{key} wanted {beside if others else wants}, reads {got}")
        if case.stage(entry) == "in force" and not case.state(entry).old:
            planned = set(case.days_of(entry, PLANNED))
            has = {d for d in case.days_of(entry, FORCE) if d in planned}
            begun = case.done(entry, TODAY)
            left = sorted(has & core.waits.get(entry.operation, set())) if begun else []
            if left and got is not None and planned:
                faults.append(f"{how}{key} reads {got}, its record of {left} waits")
    for operation in {s.operation for s in case.steps}:
        # Not while a signed move whose day has come waits for the morning's job,
        # one in force ahead of its date, nor with an exit an older version
        # closed: its row is the last word.
        steps = [s for s in case.steps if s.operation == operation]
        due = [s for s in steps if (d := case.day(s, DATED)) and d <= TODAY]
        ahead = [
            s for s in steps if (d := case.day(s, FORCE)) and d > TODAY and case.done(s, TODAY)
        ]
        if ahead or any(case.stage(s) == "sent" for s in due):
            continue
        if any(case.state(s).old and not s.enters and not s.fate for s in steps):
            continue
        if core.shown(operation, operations) != case.is_in(TODAY, FORCE, operation):
            faults.append(f"{how}the CRM shows the wrong side today: {core.rows}")
    return faults


# -- the tests ---------------------------------------------------------------------------

FULL = os.environ.get("MATRIX") == "full"
#: One case in so many by default; prime to the size of every product above.
STRIDE = 1 if FULL else 1009
PARTS = 16 if FULL else 1


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("family", FAMILIES)
def test_every_day_reads_as_the_facts_say(family: str, part: int):
    make, size = FAMILIES[family]
    faults, count = [], 0
    for i, case in enumerate(make()):
        if i % STRIDE == 0 and i // STRIDE % PARTS == part:
            count += 1
            faults += [f"{case}: {fault}" for fault in check(case)]
    assert count >= size // STRIDE // PARTS
    assert faults[:10] == [], f"{len(faults)} faults over {count} cases"


@pytest.mark.parametrize("family", FAMILIES)
def test_the_number_of_cases(family: str):
    """Recorded in the hand-over note."""
    make, size = FAMILIES[family]
    assert sum(1 for _case in make()) == size


#: The rule with one thing taken out of it, or turned round: what, its text, the
#: text in its place.
BROKEN = {
    "the last announced rules": (
        "sorted(found, key=lambda m: m.order)",
        "sorted(found, key=lambda m: m.expected)",
    ),
    "a take-back that moves nothing": ("if not acting or acting[-1].undoes is None:", "if True:"),
    "a step taken back is struck out": ("struck.add(move.undoes)", "pass"),
    "out when nothing is left": ("return None if last.entering else last", "return last"),
    "a step dated later rules since": ("_since(left[-1]) <= _since(last)", "True"),
    "an older entry begins no stay": (
        "if current and rules and enters and rules.order <= current.entry.order:",
        "if False:",
    ),
    "a sent move is not in force": (
        "m.standing == Standing.IN_FORCE]",
        "m.standing >= Standing.SENT]",
    ),
    "the last day is the day before": ("end=day - _DAY", "end=day"),
    "a dated end before one planned": ("if by is None:\n", "if ahead is not None:\n"),
    "an undated exit leaves": ("if undated:", "if undated and False:"),
    "never planned in, aside": ("if ahead is None:\n            row", "if False:\n            row"),
    "authorised until its day": ("if not entry.reached:", "if False:"),
    "its last day once planned": (
        "_first(start), ahead.end, entry.ref",
        "_first(start), None, entry.ref",
    ),
    "active before leaving": (
        "if there is not None and _active_first",
        "if False and _active_first",
    ),
    "active until its last planned day": (
        "_active_first(row, entry, start, there.end)",
        "_active_first(row, entry, start, None)",
    ),
    "active before ended": (
        "if _active_first(row, stay.entry",
        "if False and _active_first(row, stay.entry",
    ),
    "only while a record waits": (
        "day is None:\n        return False",
        "entry.history:\n        return False\n    day = day or start",
    ),
    "a stay that goes on over a comeback": (
        "if (day in back if day > first else not entry.history)",
        "if day == first and not entry.history",
    ),
    "a waiting record of these days": (
        "if record.first <= (last or datetime.date.max)",
        "if True",
    ),
    "an ended row keeps its days": (
        "row.held.status == RegulatoryStatus.ENDED",
        "row.held.status in _IN",
    ),
    "a row of history goes back": (
        "if again or held.status == RegulatoryStatus.LEAVING or",
        "if again or",
    ),
    "to its prior procedure": (
        "ref = prior.ref if prior is not None else held.ref",
        "ref = held.ref",
    ),
    "history is the last word": ("if any(m.history and m.order", "if any(False and m.order"),
    "withdrawn without dates": (
        "RowState(RegulatoryStatus.WITHDRAWN, ref=",
        "RowState(RegulatoryStatus.WITHDRAWN, entry.day, ref=",
    ),
    "leaving names its exit": (
        "last, _ref(by, entry, timeline.moves)\n",
        "last, entry.ref\n",
    ),
    "ended names its exit": (
        "ref = _ref(stay.by, stay.entry, row.timeline.moves)",
        "ref = stay.entry.ref",
    ),
    "a taken back exit names nothing": ("b.own == m.own and b.order > m.order", "False"),
    "the exit between two entries": ("if by is not None and by.entering:", "if False:"),
    "an exit to come of an entry to come": ("    if after:\n", "    if False:\n"),
    "no last day before the first": ("last < entry.day", "False"),
    "dated once signed": ("signed = entry.day if", "signed = None if"),
    "planned days beside another": ("        _take_planned_days(row, on)", "        pass"),
    "aside when planned out": (
        "    if ahead is None:\n        # Another",
        "    if False:\n        # Another",
    ),
    "aside until it is signed": ("entry.day is None and ahead.start <= on", "False"),
    "only while another is in": ("any(s.covers(on) for s in row.timeline.now)", "True"),
    "aside for the active write": ("    if any(row.first for row in shown):", "    if False:"),
    "only where they share a day": ("any(overlap(held, state) for state in written)", "True"),
    "always where they do": ("any(overlap(held, state) for state in written)", "False"),
}


def _with(old: str, new: str) -> ModuleType:
    source = inspect.getsource(timeline)
    assert source.count(old) == 1, f"{old!r} is {source.count(old)} times in the rule"
    broken = ModuleType("tests.engine.broken_timeline")
    sys.modules[broken.__name__] = broken  # dataclasses look their module up
    text = compile(source.replace(old, new), "broken_timeline.py", "exec")
    exec(text, broken.__dict__)  # noqa: S102 — the rule's own source, one thing changed
    return broken


@pytest.mark.parametrize("what", BROKEN)
def test_a_rule_broken_is_seen(what: str):
    """The calendar does not follow the engine: whatever is taken out of the
    rule leaves faults."""
    broken = _with(*BROKEN[what])
    samples = [islice(make(), 0, None, 149) for make, _size in FAMILIES.values()]
    for case in chain.from_iterable(zip(*samples, strict=False)):
        try:
            if check(case, broken):
                return
        except (AttributeError, TypeError):
            return  # broken for good
    pytest.fail(f"nothing sees it: {what}")
