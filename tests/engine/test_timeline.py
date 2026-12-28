"""``engine.timeline`` along a time axis, without a database.

The correction matrix (``test_correction_matrix.py``) files real events and
costs a second a shape, so it cannot also move every effect date around every
step. Here a meter's changes are made as filing leaves them and the rest is the
real code (``effects._pins``, ``_mark_effect_days``, ``_meter_states``) against
a core kept in memory: its EXCLUDE, its CHECK and its alignment trigger
(``crm_test_schema.sql``). That is cheap enough to vary, all together:

- the timeline: 1 to 3 steps, starting in or out, in the past or to come;
- the procedures: one for all, or one each; sent or in force, answered in any
  order, their effect dates before, between or after the steps;
- a correction (a step moved either way, a record deleted) before anything
  took effect, or once some of it did;
- every status of the route, synced: sent, reviewed (3), accepted (4, no
  date), signed (4, dated), in force.

After EVERY write: the core refuses nothing, planning again writes nothing, no
two rows of the meter share a day, and what the write turned active in the CRM's
own records is what the entry in force has, as planned: never the days of a
comeback still to come. On every day of the job, the CRM's own reading
of the rows (``latestBySubject``) says the meter is in exactly when the GRD has
it in, from max(effect date, own day) on, the last move announced ruling, and
the record of that day is active. At the end no row still waits, and the CRM's
own record of the meter is split on the days the GRD's stays begin and end,
nowhere else.

A fixed stride of the shapes runs by default, all with ``MATRIX=full``.
"""

from __future__ import annotations

import datetime
import os
from collections.abc import Coroutine, Iterator
from dataclasses import dataclass, replace
from itertools import pairwise, product
from types import SimpleNamespace
from typing import Any

import pytest

from engine import effects
from engine.steps import LEFT_THE_CRM
from engine.timeline import Move, RowState, Standing, arrival, rows_of, ruling
from ports.crm_engine import Days, Episode, RowKey
from regulators.testing.fake import FakeRegulator
from shared.const import ChangeStatus, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel
from tests.crm_reads import rank

D = datetime.date
ONE = datetime.timedelta(days=1)
TODAY = D(2026, 11, 2)
EAN = "541448800000000001"
OPERATION = 1

PLUGIN = FakeRegulator()
_ENTRY = PLUGIN.catalogue().get("FAKE_CHANGE", 1)
assert _ENTRY is not None
DEFINITION = _ENTRY.definition
ROUTE = ("sent", "reviewed", "accepted", "signed")

TRACKED = (2, 3, 4, 5)
IN = (int(RegulatoryStatus.ACTIVE), int(RegulatoryStatus.LEAVING))


@dataclass
class Row:
    id: int
    status: int
    start: D | None
    end: D | None
    ref: str | None


@dataclass
class Record:
    """The CRM's own row of the meter in the operation (``meter_data``)."""

    start: D
    end: D | None
    active: bool = False
    by: RowKey | None = None  # the row that turned it active, since it was last edited


class Core:
    """``regulatory_link_status`` and ``meter_data``, one meter."""

    def __init__(self) -> None:
        self.rows: dict[RowKey, Row] = {}
        self.records: list[Record] = []

    def write(self, key: RowKey, state: RowState) -> None:
        assert not (state.valid_from and state.valid_to and state.valid_from > state.valid_to)
        row = self.rows.get(key)
        if row is None:
            row = self.rows[key] = Row(len(self.rows) + 1, 0, None, None, None)
        row.status, row.start, row.end, row.ref = (
            int(state.status),
            state.valid_from,
            state.valid_to,
            state.ref,
        )
        if row.status == 5 and row.start is not None:
            self._align(key, row.start, row.end)

    def _align(self, key: RowKey, start: D, end: D | None) -> None:
        """``align_meter_data_with_regulatory``: the records of one stay."""
        follows: D | None = None
        for record in sorted(self.records, key=lambda r: r.start):
            if record.end is not None and record.end < start:
                continue
            if end is not None and record.start > end:
                continue
            if follows is not None and record.start != follows:
                break  # out in between: another stay
            follows = record.end + ONE if record.end is not None else None
            if record.active:
                continue
            target = record
            if record.start < start:
                target = Record(start, record.end)
                record.end = start - ONE
                self.records.append(target)
            if end is not None and (target.end is None or target.end > end):
                self.records.append(Record(end + ONE, target.end))
                target.end = end
            target.active, target.by = True, key

    def waiting(self) -> dict[tuple[int, str], list[Days]]:
        waits: list[Days] = []
        since = before = None
        for record in sorted(self.records, key=lambda r: r.start):
            if before is None or before.end is None or before.end + ONE != record.start:
                since = record.start
            if not record.active:
                waits.append(Days(record.start, record.end, since))
            before = record
        return {(OPERATION, EAN): waits}

    def refuses(self, key: RowKey, state: RowState) -> bool:
        return int(state.status) in TRACKED and any(
            row.status in TRACKED
            and other != key
            and (row.start or D.min) <= (state.valid_to or D.max)
            and (state.valid_from or D.min) <= (row.end or D.max)
            for other, row in self.rows.items()
        )

    def episodes(self) -> dict[RowKey, Episode]:
        return {
            key: Episode(
                row.id, OPERATION, 1, EAN, key[0], row.status, row.start, row.end, row.ref, key[3]
            )
            for key, row in self.rows.items()
        }

    def badge(self, day: D) -> Row | None:
        """crm-backend's ``latestBySubject``."""
        rows = sorted(
            self.rows.values(), key=lambda r: (rank(r.status, r.start, r.end, day), -r.id)
        )
        return rows[0] if rows else None

    # -- what ``_pins`` reads of the CRM
    async def live_episode(self, _community: int, **_kw: Any) -> Episode | None:
        live = [e for e in self.episodes().values() if 1 <= e.regulatory_status <= 6]
        return max(live, key=lambda e: e.id) if live else None

    async def active_keys(self, _community: int, _operation: int) -> list[Episode]:
        return []


class OracleError(AssertionError):
    pass


class Meter:
    """One meter's changes and procedures, driven a day at a time."""

    def __init__(self) -> None:
        self.core = Core()
        self.changes: list[ChangeModel] = []
        self.procedures: dict[int, SimpleNamespace] = {}
        self.today = TODAY
        self.edited = D.min  # when a person last changed the CRM's records

    # -- filing
    def procedure(self) -> int:
        number = len(self.procedures) + 1
        self.procedures[number] = SimpleNamespace(step="draft", effective=None)
        return number

    def file(self, entering: bool, day: D, procedure: int, **marks: Any) -> ChangeModel:
        change = ChangeModel(
            id=len(self.changes) + 1,
            id_community=1,
            id_sharing_operation=OPERATION,
            kind="meter_added" if entering else "meter_removed",
            subject_type=1,
            subject_ref=EAN,
            payload_json={"effective_date": day.isoformat(), **marks},
            status=int(ChangeStatus.ATTACHED),
            id_dossier=procedure,
        )
        self.changes.append(change)
        self.sync()
        return change

    # -- planning
    def _places(self, going: int | None = None) -> dict[int, effects._Procedure]:
        placed = {}
        for number, p in self.procedures.items():
            step = "in_force" if number == going else p.step
            placed[number] = effects._Procedure(
                id=number,
                step=step,
                common=DEFINITION.step(step).common_status,
                effective_date=p.effective,
                definition=DEFINITION,
                plugin=PLUGIN,
                overridden=number == going,
            )
        return placed

    def plan(self, going: int | None = None) -> dict[RowKey, RowState]:
        procedures = self._places(going)
        pins = _done(
            effects._pins(None, self.core, 1, self.changes, procedures, {}, persist=False)  # type: ignore[arg-type]
        )
        for change in self.changes:
            if change.id in pins:
                change.payload_json = {**change.payload_json, "episode": pins[change.id]}
        effects._mark_effect_days(self.changes, procedures)
        held = self.core.episodes()
        states = effects._meter_states(
            self.changes, pins, procedures, held, self.core.waiting(), {}, on=self.today
        )
        return {
            key: state
            for key, state in states.items()
            if state is not None and (key not in held or RowState.of(held[key]) != state)
        }

    def sync(self, going: int | None = None) -> None:
        for turn in range(3):
            writes = self.plan(going)
            self._apply(writes)
            if going is not None:
                self.procedures[going].step = "in_force"
                for change in self.changes:
                    if change.id_dossier == going and change.status == int(ChangeStatus.ATTACHED):
                        change.status = int(ChangeStatus.APPLIED)
                going = None
            if not any(s.status == RegulatoryStatus.ACTIVE for s in writes.values()):
                break
            if turn == 2:
                raise OracleError("an ACTIVE write planned again and again")
        if again := self.plan():
            raise OracleError(f"{self.today}: planning again writes {again}")

    def _apply(self, writes: dict[RowKey, RowState]) -> None:
        waiting = dict(writes)
        for key, state in writes.items():
            if int(state.status) not in TRACKED:
                self._write(key, waiting.pop(key))
        while waiting:
            clear = [k for k, state in waiting.items() if not self.core.refuses(k, state)]
            if not clear:
                raise OracleError(
                    f"{self.today}: the core refuses {waiting}, holding {self.core.rows}"
                )
            for key in clear:
                if not self.core.refuses(key, waiting[key]):
                    self._write(key, waiting.pop(key))

    def _write(self, key: RowKey, state: RowState) -> None:
        """After each write, on its own: a record it turned active is one the
        entry in force has, as planned; the record of a comeback waits for the
        comeback's own entry."""
        before = {id(r) for r in self.core.records if r.active}
        self.core.write(key, state)
        for record in self.core.records:
            if not record.active or id(record) in before:
                continue
            last = record.end or D.max
            for day in {record.start, *(d for d, _c in self._planned() if d <= last)}:
                if day < record.start or (day < self.today and self.grd_has_it(day)):
                    continue
                holds = self._planned_on(day)
                if holds is None or holds.kind != "meter_added":
                    raise OracleError(f"{self.today}: {record} active, planned out on {day}")
                began = day
                while (was := self._planned_on(began - ONE)) and was.kind == "meter_added":
                    began -= ONE
                if holds.status != int(ChangeStatus.APPLIED) and began > (state.valid_from or day):
                    raise OracleError(f"{self.today}: {record} active, {holds.id} not in force")

    def _planned(self) -> list[tuple[D, ChangeModel]]:
        """The moves in force and those still to come, by the day each is
        expected."""
        live = (int(ChangeStatus.APPLIED), int(ChangeStatus.ATTACHED))
        moves = [c for c in self.changes if c.status in live]
        return [(max(self.effective(c), _own(c)), c) for c in moves]

    def _planned_on(self, day: D) -> ChangeModel | None:
        return self._last_word([c for expected, c in self._planned() if expected <= day])

    def _last_word(self, acting: list[ChangeModel]) -> ChangeModel | None:
        """Of these moves, the last one announced that says where the meter is.
        One taken back and its take-back are as if never told; with nothing
        left, it is out."""
        if not acting:
            return None
        acting = sorted(acting, key=lambda c: c.payload_json.get("announced_again") or c.id)
        backs = {c.id: c.payload_json.get("takes_back") for c in acting}
        told = [c for c in acting if backs[c.id] is None and c.id not in {*backs.values()} - {None}]
        inside = bool(told) and told[-1].kind == "meter_added"
        says = [c for c in acting if (c.kind == "meter_added") == inside]
        return says[-1] if says else None

    # -- the GRD's side, on its own: a move in force rules from its effect day
    def effective(self, change: ChangeModel) -> D:
        return self.procedures[change.id_dossier or 0].effective or D.min

    def grd_has_it(self, day: D) -> bool:
        applied = [c for c in self.changes if c.status == int(ChangeStatus.APPLIED)]
        rules = self._last_word([c for c in applied if max(self.effective(c), _own(c)) <= day])
        return rules is not None and rules.kind == "meter_added"

    def run_to(self, day: D, *days: D) -> None:
        """The daily job on each day something happens until ``day``."""
        for stop in sorted({d for d in days if self.today < d < day} | {day}):
            self.today = max(self.today, stop)
            for number, p in sorted(self.procedures.items()):
                if p.step == "signed" and p.effective <= self.today:
                    self.sync(number)
            self.sync()
            badge = self.core.badge(self.today)
            shown = badge is not None and badge.status in IN and badge.start is not None
            if shown and badge is not None and badge.start is not None:
                shown = badge.start <= self.today and (badge.end is None or self.today <= badge.end)
            if shown != self.grd_has_it(self.today):
                raise OracleError(
                    f"{self.today}: the CRM shows {badge}, the GRD has it: "
                    f"{self.grd_has_it(self.today)}; rows {self.core.rows}"
                )
            self.in_and_waiting(self.today)

    def in_and_waiting(self, day: D) -> None:
        """The CRM's record of a day the GRD has the meter is active, if that
        stay began since a person last changed the records (what was written
        active before that, the CRM has moved since)."""
        if not self.grd_has_it(day):
            return
        began = day
        while self.grd_has_it(began - ONE):
            began -= ONE
        waits = [r for r in self.core.records if r.start <= day <= (r.end or day) and not r.active]
        if waits and began > self.edited:
            raise OracleError(f"{day}: in, but its record waits: {self.core.records}")

    def sign(self, number: int, effective: D) -> None:
        for step in ROUTE:
            if ROUTE.index(step) <= _place(self.procedures[number].step):
                continue
            self.procedures[number].step = step
            if step == "signed":
                self.procedures[number].effective = effective
            self.sync()


def _done(coroutine: Coroutine[Any, Any, Any]) -> Any:
    """The result of a coroutine that awaits nothing outside this module."""
    try:
        coroutine.send(None)
    except StopIteration as finished:
        return finished.value
    raise AssertionError("it waits for something")


def _place(step: str) -> int:
    return ROUTE.index(step) if step in ROUTE else -1


def _own(change: ChangeModel) -> D:
    return D.fromisoformat(change.payload_json["effective_date"])


# -- the shapes ----------------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    start_in: bool
    steps: int
    past: bool  # the first step weeks ago, or weeks ahead
    split: bool
    states: tuple[str, ...]  # per procedure, when corrected: "S" or "F"
    first_effect: int  # effect dates of those in force: days from the first step
    correction: tuple[str, int, int] | None
    after: bool  # corrected once what is in force took effect
    last_effect: int  # effect dates of the rest: days from the first step
    reversed_answers: bool

    def __str__(self) -> str:
        what = "none" if self.correction is None else "".join(str(x) for x in self.correction)
        return (
            f"{'in' if self.start_in else 'out'}{self.steps}-{''.join(self.states)}"
            f"{'-split' if self.split else ''}{'-past' if self.past else ''}"
            f"-e{self.first_effect}-{what}{'-after' if self.after else ''}"
            f"-l{self.last_effect}{'-rev' if self.reversed_answers else ''}"
        )


GAP = 20


def shapes() -> Iterator[Shape]:
    for start_in, n, past, split in product((True, False), (1, 2, 3), (False, True), (False, True)):
        if split and n == 1:
            continue
        for states in product("FS", repeat=n if split else 1):
            effects_of = (-9, 5, GAP + 5, n * GAP + 5) if "F" in states else (-9,)
            corrections: list[tuple[str, int, int] | None] = [None]
            corrections += [("move", k, d) for k in range(n) for d in (-7, 7)]
            corrections += [("delete", k, 0) for k in range(n)]
            for first, correction, after, last, rev in product(
                effects_of, corrections, (False, True), (-5, 9, n * GAP + 12), (False, True)
            ):
                if after and ("F" not in states or correction is None):
                    continue
                if rev and correction is None and (not split or states.count("S") < 2):
                    continue
                yield Shape(start_in, n, past, split, states, first, correction, after, last, rev)


SHAPES = list(shapes())
STRIDE = 1 if os.environ.get("MATRIX") == "full" else 37


def run(shape: Shape) -> Meter:
    meter = Meter()
    base = TODAY + (-50 if shape.past else 40) * ONE
    directions = [shape.start_in == (i % 2 == 0) for i in range(shape.steps)]
    days = [base + i * GAP * ONE for i in range(shape.steps)]
    known: list[tuple[bool, D]] = []
    if not shape.start_in:
        first = meter.procedure()
        entered = base - 90 * ONE
        known.append((True, entered))
        _record(meter, known)
        meter.file(True, entered, first)
        meter.sign(first, TODAY + ONE)
        meter.run_to(TODAY + ONE)

    numbers: list[int] = []
    originals: list[ChangeModel] = []
    for i, (entering, day) in enumerate(zip(directions, days, strict=True)):
        if shape.split or i == 0:
            numbers.append(meter.procedure())
        known.append((entering, day))
        _record(meter, known)
        originals.append(meter.file(entering, day, numbers[-1]))
        if shape.split or i == shape.steps - 1:
            meter.procedures[numbers[-1]].step = "sent"
            meter.sync()

    watched = [d + o * ONE for d in days for o in (-7, -1, 0, 1, 7, 8)]
    for number, state in zip(numbers, shape.states, strict=True):
        if state == "F":
            effective = max(meter.today + 2 * ONE, base + shape.first_effect * ONE)
            meter.sign(number, effective)
            if shape.after or shape.correction is None:
                meter.run_to(effective, *watched)
    for number, state in zip(numbers, shape.states, strict=True):
        if state == "F" and meter.procedures[number].step == "signed" and shape.after:
            meter.run_to(meter.procedures[number].effective, *watched)

    if shape.correction is not None:
        meter.today += ONE
        _correct(meter, shape, known, originals, directions, days)
    waiting = [n for n, p in meter.procedures.items() if p.step in ("sent", "signed")]
    unsigned = [n for n in waiting if meter.procedures[n].step == "sent"]
    if shape.reversed_answers:
        unsigned.reverse()
    end = max([*days, meter.today]) + 60 * ONE
    for i, number in enumerate(unsigned):
        effective = max(meter.today + 2 * ONE, base + (shape.last_effect + i) * ONE)
        meter.sign(number, effective)
    effective_dates = [p.effective for p in meter.procedures.values() if p.effective]
    watched += [d + o * ONE for d in effective_dates for o in (0, 1)]
    meter.run_to(end, *watched)
    _over(meter, known)
    return meter


def _record(meter: Meter, known: list[tuple[bool, D]]) -> None:
    """The CRM's records follow what a person says of the meter: a new stay is
    a waiting record; one whose first or last day moves keeps its status, and
    the days it was split on."""
    records: list[Record] = []
    start: D | None = None
    for entering, day in [*known, (False, None)]:
        if entering:
            start = day
        elif start is not None:
            end = day - ONE if day is not None else None
            kept = [
                Record(max(r.start, start), _earliest(r.end, end), r.active)
                for r in sorted(meter.core.records, key=lambda r: r.start)
                if (end is None or r.start <= end) and (r.end is None or r.end >= start)
            ]
            if kept:
                # The record before a deleted one runs on until the next.
                for record, following in pairwise(kept):
                    record.end = following.start - ONE
                kept[0].start, kept[-1].end = start, end
            records += kept or [Record(start, end)]
            start = None
    meter.core.records = records
    meter.edited = meter.today


def _earliest(one: D | None, two: D | None) -> D | None:
    return min(one or D.max, two or D.max) if one or two else None


def _correct(
    meter: Meter,
    shape: Shape,
    known: list[tuple[bool, D]],
    originals: list[ChangeModel],
    directions: list[bool],
    days: list[D],
) -> None:
    """crm-backend's ``membershipCorrection``, as filing leaves it: every step
    from the first changed one taken back, latest first, then announced again;
    a step announced again unchanged cancels its take-back."""
    assert shape.correction is not None
    what, k, shift = shape.correction
    offset = len(known) - len(days)
    corrective = meter.procedure()
    # The CRM's records first: its events follow the edit.
    if what == "move":
        known[offset + k] = (directions[k], days[k] + shift * ONE)
    else:
        del known[offset + k : offset + k + 2]
    _record(meter, known)
    backs = {}
    for i in range(len(days) - 1, k - 1, -1):
        backs[i] = meter.file(not directions[i], days[i], corrective, takes_back=originals[i].id)
    kept = range(k + 1, len(days)) if what == "move" else range(k + 2, len(days))
    if what == "move":
        meter.file(directions[k], days[k] + shift * ONE, corrective)
    for i in kept:
        backs[i].status = int(ChangeStatus.CANCELLED)
        twin = meter.file(directions[i], days[i], corrective)
        twin.status = int(ChangeStatus.CANCELLED)
        originals[i].payload_json = {
            **originals[i].payload_json,
            "announced_again": twin.id,
        }
        meter.sync()
    meter.procedures[corrective].step = "sent"
    meter.sync()


def _over(meter: Meter, known: list[tuple[bool, D]]) -> None:
    waiting = [r for r in meter.core.rows.values() if r.status not in (5, 6, 7, 8, 9)]
    if waiting:
        raise OracleError(f"still waiting at the end: {waiting}")
    # The CRM's records: split only on a day a step was on, or took effect;
    # active on every stay of the GRD.
    boundaries = {d for _in, d in known}
    for change in meter.changes:
        boundaries |= {_own(change), max(meter.effective(change), _own(change))}
    for record in meter.core.records:
        if record.start not in boundaries:
            raise OracleError(f"record split on {record.start}: {meter.core.records}")
        for day in {record.start, record.end or meter.today}:
            meter.in_and_waiting(day)


@pytest.mark.parametrize("part", range(20))
def test_every_shape(part: int):
    faults = []
    for shape in SHAPES[part * STRIDE // 20 if STRIDE > 1 else part :: STRIDE * 20]:
        try:
            run(shape)
        except OracleError as fault:
            faults.append(f"{shape}: {fault}")
    assert not faults, f"{len(faults)} faults\n" + "\n".join(faults[:5])


def test_the_number_of_shapes():
    """Recorded in the hand-over note."""
    assert len(SHAPES) > 10_000


# -- the rule, on a few moves ------------------------------------------------------------


def _held(origin: int, state: RowState, number: int = 1) -> Episode:
    """The core's row once ``state`` was written."""
    return Episode(
        id=origin,
        id_sharing_operation=OPERATION,
        subject_type=1,
        subject_ref=EAN,
        id_dossier_origin=origin,
        regulatory_status=int(state.status),
        valid_from=state.valid_from,
        valid_to=state.valid_to,
        regulatory_ref=state.ref,
        episode_no=number,
    )


NOVEMBER = D(2026, 11, 1)


def _moves(*steps: tuple[bool, int, int | None], standing: Standing = Standing.IN_FORCE) -> list:
    """(entering, own day of November, row)."""
    return [
        Move(
            change=i,
            order=i,
            entering=entering,
            row=(row or i, 1, EAN, 1),
            standing=standing,
            own=D(2026, 11, day),
            day=D(2026, 11, day) if standing == Standing.IN_FORCE else None,
            reached=standing == Standing.IN_FORCE,
            ref=str(row or i),
            shows=None if standing == Standing.IN_FORCE else RegulatoryStatus.PENDING_GRD,
        )
        for i, (entering, day, row) in enumerate(steps, start=1)
    ]


# -- what a stay is told, at its seams -------------------------------------------------


def _day(number: int) -> D:
    return D(2026, 11, number)


def _in_since_the_third() -> tuple[Meter, list[tuple[bool, D]]]:
    """In force from the 3rd, on the 3rd."""
    meter, known = Meter(), [(True, _day(3))]
    _record(meter, known)
    first = meter.procedure()
    meter.file(True, _day(3), first)
    meter.sign(first, _day(3))
    meter.run_to(_day(3))
    return meter, known


def _told(meter: Meter) -> list[tuple[str, D | None, D | None]]:
    """The rows, oldest first."""
    rows = sorted(meter.core.rows.values(), key=lambda r: r.id)
    return [(RegulatoryStatus(r.status).name, r.start, r.end) for r in rows]


def test_an_entry_written_ahead_of_its_step_stays():
    """The core took the in-force write, then the step failed: until the next
    run completes it, planning from the step before undoes nothing."""
    meter = Meter()
    first = meter.procedure()
    meter.file(True, _day(3), first)
    meter.sign(first, _day(3))
    meter.today = _day(3)
    meter._apply(meter.plan(going=first))
    assert _told(meter) == [("ACTIVE", _day(3), None)]
    assert meter.plan() == {}


def test_an_exit_written_ahead_of_its_step_stays():
    """The same of the exit: ended in the core, still signed here. Active
    again for the time of a sync, the row would turn every record of the meter
    still waiting active, each day the step keeps failing."""
    meter, known = _in_since_the_third()
    second = meter.procedure()
    _record(meter, [*known, (False, _day(12))])
    meter.file(False, _day(12), second)
    meter.sign(second, _day(12))
    meter.today = _day(12)
    meter._apply(meter.plan(going=second))
    assert _told(meter) == [("ENDED", _day(3), _day(11))]
    assert meter.plan() == {}


def test_an_exit_and_its_take_back_on_one_morning_leave_the_stay_open():
    """Out on the 10th, back on the 13th, out on the 15th; then the record of
    the 13th is deleted. The GRD dates the first two steps on the 20th, the last
    exit and the correction on the 15th. That morning the exit's in-force write
    ends the row, and the correction's, a moment later, opens it again: the row
    was not ended ahead by the exit signed for the 20th."""
    meter, known = _in_since_the_third()
    one, two, three, correction = (meter.procedure() for _ in range(4))
    _record(meter, [*known, (False, _day(10))])
    meter.file(False, _day(10), one)
    comeback = meter.file(True, _day(13), two)
    exit_ = meter.file(False, _day(15), three)
    meter.file(True, _day(15), correction, takes_back=exit_.id)
    meter.file(False, _day(13), correction, takes_back=comeback.id)
    for number, day in ((one, 20), (two, 20), (three, 15), (correction, 15)):
        meter.sign(number, _day(day))
    meter.run_to(_day(15))
    assert _told(meter)[0] == ("LEAVING", _day(3), _day(19))
    meter.run_to(_day(20))
    assert _told(meter)[0] == ("ENDED", _day(3), _day(19))


def test_a_stay_after_a_break_is_not_the_first_one_s():
    """Out from the 10th, the exit taken back by a correction in force on the
    15th only: the meter is out for five days. The row of the first stay is
    over; the second is that of the step that brought the meter back, whatever
    the correction took back after it."""
    meter, known = _in_since_the_third()
    one, two, three, correction = (meter.procedure() for _ in range(4))
    _record(meter, [*known, (False, _day(6))])
    meter.file(False, _day(6), one)
    comeback = meter.file(True, _day(8), two)
    exit_ = meter.file(False, _day(10), three)
    meter.file(True, _day(10), correction, takes_back=exit_.id)
    meter.file(False, _day(8), correction, takes_back=comeback.id)
    for number, day in ((one, 25), (two, 25), (three, 10), (correction, 15)):
        meter.sign(number, _day(day))
    meter.run_to(_day(12), _day(10))
    assert _told(meter)[0] == ("ENDED", _day(3), _day(9))
    meter.run_to(_day(15))
    assert _told(meter)[0] == ("ENDED", _day(3), _day(9))
    assert _told(meter)[2] == ("LEAVING", _day(15), _day(24))


@pytest.mark.parametrize("exit_step", ["signed", "sent", "draft"])
def test_the_record_of_a_comeback_waits_for_its_own_entry(exit_step):
    """In from the 7th; out on the 17th, back on the 27th, both filed ahead.
    On the 7th the row is written active up to the 16th: the record of the
    27th is the comeback's, still pending at the GRD."""
    meter = Meter()
    known = [(True, _day(7)), (False, _day(17)), (True, _day(27))]
    first, second, third = meter.procedure(), meter.procedure(), meter.procedure()
    _record(meter, known)
    meter.file(True, _day(7), first)
    meter.sign(first, _day(5))
    meter.run_to(_day(5))
    meter.file(False, _day(17), second)
    if exit_step == "signed":
        meter.sign(second, _day(17))
    else:
        meter.procedures[second].step = exit_step
    meter.file(True, _day(27), third)
    meter.procedures[third].step = "sent"
    meter.sync()
    meter.run_to(_day(7))
    active = [(r.start, r.end, r.active) for r in meter.core.records]
    assert active == [(_day(7), _day(16), True), (_day(27), None, False)]


def test_a_stay_that_goes_on_after_all_takes_its_records_along():
    """In since the 3rd; out on the 10th, back on the 13th, out on the 20th,
    recorded since. The first two are excluded: the GRD has the meter until
    the 19th, the record of the 13th with it."""
    meter, known = _in_since_the_third()
    draft = meter.procedure()
    steps = [(False, _day(10)), (True, _day(13)), (False, _day(20))]
    changes = []
    for entering, day in steps:
        known.append((entering, day))
        _record(meter, known)
        changes.append(meter.file(entering, day, draft))
    for change in changes[:2]:
        change.status = int(ChangeStatus.EXCLUDED)
    meter.sync()
    assert [(r.start, r.end, r.active) for r in meter.core.records] == [
        (_day(3), _day(9), True),
        (_day(13), _day(19), True),
    ]


def _out_and_back() -> tuple[Meter, list[ChangeModel]]:
    """In since the 3rd; out on the 10th, back on the 13th, both in a draft."""
    meter, known = _in_since_the_third()
    draft, changes = meter.procedure(), []
    for entering, day in [(False, _day(10)), (True, _day(13))]:
        known.append((entering, day))
        _record(meter, known)
        changes.append(meter.file(entering, day, draft))
    return meter, changes


def _records(meter: Meter) -> list[tuple[D, D | None, bool]]:
    return [(r.start, r.end, r.active) for r in meter.core.records]


@pytest.mark.parametrize("fate", [ChangeStatus.EXCLUDED, ChangeStatus.REFUSED])
def test_the_record_after_a_gap_the_grd_never_had_is_active_too(fate):
    """The GRD has the meter all along: the record of the 13th is of the same
    stay, which goes on without an end."""
    meter, changes = _out_and_back()
    meter.sync()
    assert _records(meter) == [(_day(3), _day(9), True), (_day(13), None, False)]
    for change in changes:
        change.status = int(fate)
    meter.sync()
    assert _records(meter) == [(_day(3), _day(9), True), (_day(13), None, True)]
    assert _told(meter)[0] == ("ACTIVE", _day(3), None)


def test_the_record_of_a_comeback_the_grd_dates_later_is_the_first_stay_s_until_then():
    """Both signed for the 15th: the meter never leaves. The comeback's record
    begins on the 13th, two days before its own entry takes over."""
    meter, _changes = _out_and_back()
    draft = max(meter.procedures)
    meter.sign(draft, _day(15))
    meter.run_to(_day(20), _day(10), _day(13), _day(15))
    assert all(active for _start, _end, active in _records(meter))
    assert _told(meter) == [("ENDED", _day(3), _day(14)), ("ACTIVE", _day(15), None)]


def test_a_record_whose_entry_is_not_known_yet_is_left_alone():
    """The CRM has the exit and the comeback, their events are on their way: the
    comeback will wait for its own entry."""
    meter, known = _in_since_the_third()
    _record(meter, [*known, (False, _day(10))])
    _record(meter, [*known, (False, _day(10)), (True, _day(13))])
    meter.sync()
    assert _records(meter) == [(_day(3), _day(9), True), (_day(13), None, False)]
    assert _told(meter) == [("ACTIVE", _day(3), None)]


@pytest.mark.parametrize("how", ["compensated", "left the CRM"])
def test_a_comeback_the_crm_took_back_says_nothing_of_its_record(how):
    """Half of a correction: both steps taken back, the comeback still to be
    announced again. Its record is not the stay's."""
    meter, changes = _out_and_back()
    for change in changes:
        change.status = int(ChangeStatus.CANCELLED)
        if how == "left the CRM":
            change.status = int(ChangeStatus.EXCLUDED)
            change.payload_json = {**change.payload_json, LEFT_THE_CRM: "c1"}
    meter.sync()
    assert _records(meter) == [(_day(3), _day(9), True), (_day(13), None, False)]
    assert _told(meter)[0] == ("ACTIVE", _day(3), None)


def test_the_last_day_signed_is_shown_before_one_only_planned():
    """Out on the 20th, signed; then out on the 15th, still in a draft."""
    meter, _known = _in_since_the_third()
    second, third = meter.procedure(), meter.procedure()
    meter.file(False, _day(20), second)
    meter.sign(second, _day(20))
    signed = ("LEAVING", _day(3), _day(19))
    assert _told(meter) == [signed]
    meter.file(False, _day(15), third)
    assert _told(meter) == [signed]
    assert next(iter(meter.core.rows.values())).ref == str(second)


def test_a_stay_nobody_saw_in_progress_was_one_all_the_same():
    """In from the 7th, out on the 17th, in force ahead of both days; no job
    between the 6th and the 20th. The record of those days turns active, then
    the row ends."""
    meter = Meter()
    known = [(True, _day(7)), (False, _day(17))]
    _record(meter, known)
    procedure = meter.procedure()
    for entering, day in known:
        meter.file(entering, day, procedure)
    meter.sign(procedure, _day(5))
    meter.run_to(_day(5))
    meter.today = _day(20)
    meter.sync()
    assert _told(meter) == [("ENDED", _day(7), _day(16))]
    assert [(r.start, r.end, r.active) for r in meter.core.records] == [(_day(7), _day(16), True)]


def test_an_entry_of_history_without_a_first_day_arrives_on_no_day():
    """The core's row has none: there is no day to tell, nor one before it."""
    entry = replace(_moves((True, 3, None))[0], own=None, day=D.min, history=True)
    assert arrival([entry], 1) is None


def test_an_arrival_is_told_once():
    """In, its first day corrected: the second entry arrives nowhere."""
    moves = _moves((True, 3, None), (False, 10, 1), (True, 10, None))
    assert arrival(moves, 1) == D(2026, 11, 3)
    assert arrival(moves, 3) is None


def test_a_take_back_tells_of_the_entry_it_restores_unless_told_then():
    """An exit taken back (the 4th move takes back the 2nd). The entry it left
    alone arrived on the 3rd: told then. One in force on the very day of the
    take-back, or whose only day the exit had, arrives with it."""
    long_ago = _moves((True, 3, 1), (False, 10, 1), (True, 20, None))
    same_day = [replace(long_ago[0], day=D(2026, 11, 20)), *long_ago[1:]]
    never_in = [replace(long_ago[0], day=D(2026, 11, 10)), *long_ago[1:]]
    assert arrival(long_ago, 3) == D(2026, 11, 20)  # an entry of its own

    def back(moves: list[Move]) -> list[Move]:
        return [*moves[:2], replace(moves[2], undoes=2)]

    assert arrival(back(long_ago), 3) is None
    assert arrival(back(same_day), 3) == D(2026, 11, 20)
    assert arrival(back(never_in), 3) == D(2026, 11, 20)
    assert arrival(back(same_day), 1) is None  # once


def test_a_take_back_taken_back_restores_nothing_older():
    """In on the 20th, sent; moved to the 10th, then back to the 20th before
    any of it began: the last entry takes back the take-back of the first."""
    moves = _moves((True, 20, 1), (False, 20, 1), (True, 10, 2), (False, 10, 2), (True, 20, 3))
    for at, undoes in ((1, 1), (3, 3), (4, 2)):
        moves[at] = replace(moves[at], undoes=undoes)
    assert arrival(moves, 5) == D(2026, 11, 20)


@pytest.mark.parametrize("enters", [True, False])
def test_a_take_back_that_moves_nothing_leaves_the_meter_where_it_is(enters):
    """A step the GRD has that changed nothing (the 2nd: the entry of a meter
    already in, the exit of one already out), taken back by the 3rd."""
    before = [(True, 1, None)] if not enters else []
    steps = [*before, (enters, 3, None), (enters, 10, None), (not enters, 10, None)]
    moves = _moves(*steps)
    moves[-1] = replace(moves[-1], undoes=moves[-2].change)
    for day in (D(2026, 11, 10), D(2026, 11, 20)):
        rules = ruling(moves, day)
        assert rules is not None and rules.entering is enters
    # Alone, it takes the meter back where it was.
    alone = [m for m in moves if m.change != len(before) + 1]
    rules = ruling(alone, D(2026, 11, 20))
    assert rules is alone[-1]


def test_of_two_entries_on_one_day_the_last_arrives():
    moves = _moves((True, 3, 1), (False, 3, 1), (True, 3, 1))
    assert arrival(moves, 1) is None
    assert arrival(moves, 3) == D(2026, 11, 3)


def test_alone_a_pending_row_has_no_dates_beside_another_its_own():
    one = _moves((True, 3, None), standing=Standing.SENT)
    two = _moves((True, 3, None), (False, 9, 2), (True, 20, None), standing=Standing.SENT)
    two = [m if m.entering else replace(m, standing=Standing.WAITING) for m in two]
    assert rows_of([one], {}, {}, on=NOVEMBER)[(1, 1, EAN, 1)] == RowState(
        RegulatoryStatus.PENDING_GRD, None, None, "1"
    )
    rows = rows_of([two], {}, {}, on=NOVEMBER)
    assert rows[(1, 1, EAN, 1)] == RowState(
        RegulatoryStatus.PENDING_GRD, D(2026, 11, 3), D(2026, 11, 8), "1"
    )
    assert rows[(3, 1, EAN, 1)] == RowState(
        RegulatoryStatus.PENDING_GRD, D(2026, 11, 20), None, "3"
    )


def test_a_pending_row_leaves_today_to_the_row_that_has_the_meter():
    """In since the 3rd; a correction with two entries of its own, both sent,
    neither signed. The day the first one asks for comes: the meter is still in
    by the old entry, so the CRM must not read the pending row in its place."""
    entry = _moves((True, 3, None))[0]
    later = [
        replace(m, change=i, order=i)
        for i, m in enumerate(
            _moves(
                (False, 3, 1), (True, 13, 3), (False, 20, 3), (True, 27, 5), standing=Standing.SENT
            ),
            start=2,
        )
    ]
    later[2] = replace(later[2], row=(9, 1, EAN, 1))
    held = {(1, 1, EAN, 1): _held(1, RowState(RegulatoryStatus.ACTIVE, entry.day, None, "1"))}
    asked = {}
    for day in (12, 13):
        asked[day] = rows_of([[entry, *later]], held, {}, on=D(2026, 11, day))
    pending, back = (3, 1, EAN, 1), (5, 1, EAN, 1)
    assert asked[12][pending] == RowState(
        RegulatoryStatus.PENDING_GRD, D(2026, 11, 13), D(2026, 11, 19), "3"
    )
    assert asked[13][pending] == RowState(RegulatoryStatus.LEAVING, None, None, "3")
    assert asked[13][back] == asked[12][back]


def test_the_sent_statuses_are_the_fake_regulator_s():
    assert [int(PLUGIN.episode_status(DEFINITION, step) or 0) for step in ROUTE] == [2, 3, 4, 4]
    assert DEFINITION.step("signed").common_status == ProcedureStatus.SENT


def test_a_pending_entry_followed_by_its_exit_leaves_without_a_first_day():
    """In then out in one sent procedure: one row, never active, so no first
    day (a first day on a leaving row means it was active)."""
    moves = _moves((True, 3, 1), (False, 9, 1), standing=Standing.SENT)
    assert rows_of([moves], {}, {}, on=NOVEMBER) == {
        (1, 1, EAN, 1): RowState(RegulatoryStatus.LEAVING, None, None, "1")
    }


def test_an_authorised_entry_taken_back_leaves_without_a_first_day():
    """Authorised from the 20th, moved to the 13th by a correction not in force
    yet: no day of its own is planned any more, and it never was active. Should
    the correction never be in force, the 20th still holds."""
    authorised = replace(_moves((True, 20, None))[0], reached=False)
    back, moved = _moves((False, 20, 1), (True, 13, 3), standing=Standing.SENT)
    moves = [
        authorised,
        replace(back, change=2, order=2, ref="3"),
        replace(moved, change=3, order=3, ref="3"),
    ]
    assert rows_of([moves], {}, {}, on=NOVEMBER) == {
        (1, 1, EAN, 1): RowState(RegulatoryStatus.LEAVING, None, None, "3"),
        (3, 1, EAN, 1): RowState(RegulatoryStatus.PENDING_GRD, None, None, "3"),
    }
    refused = [authorised, *(replace(m, standing=Standing.NOTHING) for m in moves[1:])]
    assert rows_of([refused], {}, {}, on=NOVEMBER)[(1, 1, EAN, 1)] == RowState(
        RegulatoryStatus.AUTHORIZED, D(2026, 11, 20), None, "1"
    )


def test_a_row_that_ends_names_the_procedure_that_ends_it():
    """An entry of another row takes over the very day an exit does. The step
    moved: the exit is its take-back, and ended the row. The exit deleted: it
    ended nothing, the row keeps its own procedure."""
    entry, leaves = _moves((True, 10, 1), (False, 20, 1))
    leaves = replace(leaves, ref="2")
    follows = replace(_moves((True, 25, 3))[0], change=3, order=3, day=D(2026, 11, 20), ref="3")
    row = (1, 1, EAN, 1)
    held = {row: _held(1, RowState(RegulatoryStatus.ACTIVE, D(2026, 11, 10), None, "1"))}
    moved = rows_of([[entry, leaves, follows]], held, {}, on=NOVEMBER)[row]
    deleted = rows_of(
        [[entry, leaves, replace(follows, own=D(2026, 11, 20))]], held, {}, on=NOVEMBER
    )[row]
    ended = RowState(RegulatoryStatus.ENDED, D(2026, 11, 10), D(2026, 11, 19), "2")
    assert (moved, deleted) == (ended, replace(ended, ref="1"))


class TestALaterMoveOnAnotherRow:
    """In from the 10th on one row; a later move, filed in another procedure,
    ends that stay at the latest the day before it takes effect."""

    ROW = (1, 1, EAN, 1)

    def _rows(self, moves: list[Move], held: RowState | None = None) -> RowState | None:
        current = {self.ROW: _held(1, held)} if held is not None else {}
        return rows_of([moves], current, {}, on=NOVEMBER)[self.ROW]

    def _exit(self, day: int, *, reached: bool) -> list[Move]:
        entry, leaves = _moves((True, 10, None), (False, day, 1))
        return [entry, replace(leaves, reached=reached, ref="2")]

    def test_before_the_row_begins_it_withdraws_it(self):
        """In on the 7th instead: nothing was ever the row's own."""
        moves = _moves((True, 10, None), (True, 7, None))
        assert self._rows(moves) == RowState(RegulatoryStatus.WITHDRAWN, ref="1")

    def test_ahead_of_both_days_the_row_reads_authorised(self):
        entry, leaves = self._exit(20, reached=False)
        moves = [replace(entry, reached=False), leaves]
        assert self._rows(moves) == RowState(
            RegulatoryStatus.AUTHORIZED, D(2026, 11, 10), D(2026, 11, 19), "1"
        )

    def test_begun_it_is_written_active_while_a_record_waits_then_leaving(self):
        """Its days only: the record of the 25th is a comeback's."""
        moves = self._exit(20, reached=False)
        waiting = [
            Days(D(2026, 11, 10), D(2026, 11, 19), D(2026, 11, 10)),
            Days(D(2026, 11, 25), None, D(2026, 11, 25)),
        ]
        active = RowState(RegulatoryStatus.ACTIVE, D(2026, 11, 10), D(2026, 11, 19), "1")
        leaving = RowState(RegulatoryStatus.LEAVING, D(2026, 11, 10), D(2026, 11, 19), "2")

        def reads(held: RowState | None, records: list[Days]) -> RowState | None:
            current = {self.ROW: _held(1, held)} if held is not None else {}
            return rows_of([moves], current, {}, on=NOVEMBER, waiting=[records])[self.ROW]

        assert reads(None, waiting) == active
        assert reads(active, waiting) == leaving  # never twice, whatever the CRM did
        assert reads(active, waiting[1:]) == reads(None, waiting[1:]) == leaving

    def test_passed_it_ends_it(self):
        moves = self._exit(20, reached=True)
        held = RowState(RegulatoryStatus.LEAVING, D(2026, 11, 10), D(2026, 11, 19), "2")
        assert self._rows(moves, held=held) == replace(held, status=RegulatoryStatus.ENDED)

    def test_a_row_already_over_keeps_its_days(self):
        """Its first day corrected once it is over (``engine.known_entry``)."""
        held = RowState(RegulatoryStatus.ENDED, D(2026, 11, 8), D(2026, 11, 19), "2")
        assert self._rows(self._exit(20, reached=True), held=held) is None
