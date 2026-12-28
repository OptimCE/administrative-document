"""A meter's rows in the core, read from ONE timeline.

A meter enters and leaves an operation by *moves*, each filed in a procedure.
Two questions about them, two timelines, one rule:

- **now**: the moves in force, each from the day it took effect;
- **planned**: the same, with the moves still to come (a draft, a deferral, one
  sent, one signed), each from the day it is expected.

The rule: on a given day the meter is where the move LATEST IN ITS SEQUENCE,
among those effective by that day, puts it. The sequence is the order the CRM
announced the moves in, so a correction rules over what it corrects whatever
their dates. A take-back strikes its step out: the meter is where the moves left
put it (out, when none is left). Taking back a
step that had changed nothing, the entry of a meter already in, moves nothing.
The days during which an entry rules are its ``Stay``: one at most, since once a
later move rules, it does for good.

**One row per entry** (its procedure, the meter, the number of the stay there:
``engine.effects`` pins it, once). The row shows, in this order:

1. its stay in force, in progress or to begin: authorised until its first day,
   with its last day once an exit is planned; then active, or leaving once it
   is planned to end;
2. else its entry still to come: what its procedure's step means (to notify,
   pending, authorised), or, once sent, leaving when an exit follows it;
3. else its stay in force that is over: ended; or withdrawn, when no day was
   its own;
4. else what became of it: refused, or withdrawn.

**A stay is written ACTIVE before it reads leaving or ended**, as long as one
of the meter's own records of its days waits in the CRM, which turns them active
on that write only (``first`` below): so is a stay that was over before anybody
saw it. That write ends on the last day the stay is planned to have: the records
after it are a comeback's, active with its own entry. It turns one run of
records, those without a day out between them. Where the GRD was not told of an
exit and its comeback, refused them, or dates both later, the CRM has the meter
out for a while and the stay goes on: the records of the comeback are the stay's
too, and take an ACTIVE write of their own, from the comeback's day
(``Timeline.waits``). The caller plans again right after each
(``engine.effects.sync``). Until its first day the row reads authorised, or
leaving without a first day when none of its days is to be (its entry taken back
by what is still to come).

**One row per day.** The core refuses two rows of one meter pending, authorised
or active over the same day (an EXCLUDE; no dates is every day). Alone, a row
still to come has no dates, or its effect date once signed. Beside another
tracked row of the meter, in this operation or another one, it takes its
planned days, which no other row of its timeline has. Once those have begun
and nobody has signed it, another row still holding the meter keeps them (the
CRM shows the newest row whose days cover today): it reads leaving without a
first day until it is signed. What is left overlapping is a meter really in two
operations: the core refuses it, rightly.

**History.** A move in force before this engine (no ``effect_day``: the
baseline's records, a procedure closed by an older version) is read from the
core's row, and that row is written only when a later move ends its stay, or
no longer does. The entries of such a procedure share its one row.

No session, no plugin, nothing of the core but the rows and the records it
holds.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Any

from ports.crm_engine import Days, Episode, RowKey
from shared.const import RegulatoryStatus

_DAY = datetime.timedelta(days=1)
#: The first day of a stay whose row has none (an old baseline without a date).
_ALWAYS = datetime.date.min

#: The statuses the core allows one row of a meter to have on a given day.
_TRACKED = frozenset(
    {
        RegulatoryStatus.PENDING_GRD,
        RegulatoryStatus.PENDING_REGULATOR,
        RegulatoryStatus.AUTHORIZED,
        RegulatoryStatus.ACTIVE,
    }
)
_IN = frozenset({RegulatoryStatus.ACTIVE, RegulatoryStatus.LEAVING})


def as_day(value: Any) -> datetime.date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


@dataclass(frozen=True)
class RowState:
    """What a row says, in absolute values."""

    status: RegulatoryStatus
    valid_from: datetime.date | None = None
    valid_to: datetime.date | None = None
    ref: str | None = None

    @classmethod
    def of(cls, episode: Episode) -> RowState:
        return cls(
            status=RegulatoryStatus(episode.regulatory_status),
            valid_from=episode.valid_from,
            valid_to=episode.valid_to,
            ref=episode.regulatory_ref,
        )

    @property
    def tracked(self) -> bool:
        return self.status in _TRACKED

    @property
    def aside(self) -> bool:
        """Leaving without a first day: it lets the meter's other rows have the
        days (``_step_aside``), or its entry is taken back before it began."""
        return self.status == RegulatoryStatus.LEAVING and self.valid_from is None

    def pinned(self) -> dict[str, Any]:
        return {
            "status": int(self.status),
            "from": self.valid_from.isoformat() if self.valid_from else None,
            "to": self.valid_to.isoformat() if self.valid_to else None,
            "ref": self.ref,
        }

    @classmethod
    def from_pin(cls, value: Mapping[str, Any]) -> RowState:
        return cls(
            status=RegulatoryStatus(int(value["status"])),
            valid_from=as_day(value.get("from")),
            valid_to=as_day(value.get("to")),
            ref=value.get("ref"),
        )


class Standing(IntEnum):
    """How far a move has gone."""

    NOTHING = 0  # refused, excluded, cancelled, lapsed: it moves nothing
    WAITING = 1  # in a draft, or deferred
    SENT = 2  # with the GRD or the regulator, its effect date known once signed
    IN_FORCE = 3


@dataclass(frozen=True)
class Move:
    """One entry or exit of a meter, as its change and its procedure stand."""

    change: int
    order: int  # its place in the sequence: where it was (last) announced
    entering: bool
    row: RowKey  # the row an entry owns; the one an exit was filed against
    standing: Standing
    own: datetime.date | None = None  # the CRM's day
    day: datetime.date | None = None  # the day it takes effect, once known
    reached: bool = False  # in force, and that day has come
    ref: str | None = None  # its procedure
    #: An entry's status while it is not in force (None: its step says nothing).
    shows: RegulatoryStatus | None = None
    history: bool = False  # in force before this engine
    undoes: int | None = None  # a take-back's: the move it takes back
    #: Taken back by the CRM before the GRD had it: a step of the meter no more.
    gone: bool = False
    #: The days of the comebacks that told the GRD nothing, never filed.
    over: frozenset[datetime.date] = frozenset()

    @property
    def expected(self) -> datetime.date | None:
        return self.day or self.own

    @property
    def live(self) -> bool:
        return self.standing != Standing.NOTHING


@dataclass(frozen=True)
class Stay:
    """The days ``entry`` holds the meter; ``by``: the move that ends them."""

    entry: Move
    start: datetime.date
    end: datetime.date | None = None
    by: Move | None = None

    def covers(self, day: datetime.date) -> bool:
        return self.start <= day and (self.end is None or day <= self.end)


def ruling(moves: Iterable[Move], day: datetime.date) -> Move | None:
    """The move that says where the meter is on ``day``: the last announced of
    those effective by then. When that is a take-back, it is the last of the
    moves left; but the take-back itself when it leaves the meter where that
    move does and that move's day is not after its own. None: the meter is out,
    no move took it out."""
    acting = _acting(moves, day)
    if not acting or acting[-1].undoes is None:
        return acting[-1] if acting else None
    left, last = _left(acting), acting[-1]
    if not left:
        return None if last.entering else last
    same = last.entering is left[-1].entering
    return last if same and _since(left[-1]) <= _since(last) else left[-1]


def _since(move: Move) -> datetime.date:
    return move.expected or datetime.date.min


def _acting(moves: Iterable[Move], day: datetime.date) -> list[Move]:
    found = [m for m in moves if m.expected is not None and m.expected <= day]
    return sorted(found, key=lambda m: m.order)


def _left(acting: Sequence[Move]) -> list[Move]:
    """The moves that stand: no take-back, nor what one strikes out (a
    take-back itself taken back strikes nothing out)."""
    struck: set[int] = set()
    left: list[Move] = []
    for move in reversed(acting):
        if move.change in struck:
            continue
        if move.undoes is None:
            left.append(move)
        else:
            struck.add(move.undoes)
    return left[::-1]


def stays(moves: Sequence[Move]) -> list[Stay]:
    """The meter's stays, in order."""
    found: list[Stay] = []
    current: Stay | None = None
    for day in sorted({m.expected for m in moves if m.expected is not None}):
        rules = ruling(moves, day)
        enters = rules is not None and rules.entering
        if current and rules and enters and rules.order <= current.entry.order:
            continue  # the same stay: a take-back left an older entry last
        if current is not None:
            found.append(replace(current, end=day - _DAY, by=rules))
        current = Stay(_brought_by(rules, moves, day, found), day) if rules and enters else None
    if current is not None:
        found.append(current)
    return found


def _brought_by(
    rules: Move, moves: Iterable[Move], day: datetime.date, before: Sequence[Stay]
) -> Move:
    """Whose stay begins on ``day``: ``rules``, unless that entry had its stay
    already and the meter has been out since. It is then what brought it back
    (the take-back of the exit), an entry with a row of its own."""
    had = {s.entry.change for s in before}
    if rules.change not in had:
        return rules
    back = [m for m in _acting(moves, day) if m.entering and m.change not in had]
    return back[-1] if back else rules


def in_force(moves: Iterable[Move]) -> list[Move]:
    return [m for m in moves if m.standing == Standing.IN_FORCE]


def arrival(moves: Sequence[Move], change: int) -> datetime.date | None:
    """The day the entry ``change`` brings the meter into the operation, or
    None when it brings nothing: another move rules on its day, or the meter
    was already there the day before (its first day corrected, an exit taken
    back in time), or nobody knows its day. A take-back that undoes an exit
    restores an older entry, which arrived on its own day, unless it never had
    one before this day."""
    moves = in_force(moves)
    entry = next((m for m in moves if m.change == change and m.entering), None)
    if entry is None or entry.day is None or entry.day == _ALWAYS:
        return None
    if ruling(moves, entry.day) is not entry:
        return None
    before = ruling(moves, entry.day - _DAY)
    if before is not None and before.entering:
        return None
    if entry.undoes is not None:
        restored = _left_ruling(moves, entry.day)
        if restored is None or restored.day is None or restored.history:
            return None
        if restored.day < entry.day and _left_ruling(moves, restored.day) is restored:
            return None
    return entry.day


def _left_ruling(moves: Sequence[Move], day: datetime.date) -> Move | None:
    left = _left(_acting(moves, day))
    return left[-1] if left else None


@dataclass(frozen=True)
class Timeline:
    """One operation's moves of the meter, and what they come to."""

    moves: Sequence[Move]
    #: The days of the meter's records there that still wait in the CRM.
    waiting: Sequence[Days]
    now: Sequence[Stay]  # what is in force
    dated: Sequence[Stay]  # with what is signed
    planned: Sequence[Stay]  # with everything still to come

    @classmethod
    def of(cls, moves: Sequence[Move], waiting: Sequence[Days]) -> Timeline:
        live = [m for m in moves if m.live]
        return cls(
            moves=moves,
            waiting=waiting,
            now=stays(in_force(moves)),
            dated=stays([m for m in live if m.day is not None]),
            planned=stays(live),
        )

    def waits(
        self, entry: Move, first: datetime.date, last: datetime.date | None
    ) -> datetime.date | None:
        """The day an ACTIVE write is to begin on to turn a record of these days
        of ``entry``'s stay that still waits; None when none does. A run begun
        after ``first`` is that of a comeback the stay goes on over: one the CRM
        still has, not one it took back, nor one whose event is on its way. The
        first run of an entry of before this engine is the core's own."""
        said = [m for m in self.moves if not m.gone]
        undone = {m.undoes for m in said}
        back = {m.own for m in said if m.entering and m.change not in undone}
        back.update(*(m.over for m in self.moves))
        runs = {
            max(record.since, first)
            for record in self.waiting
            if record.first <= (last or datetime.date.max)
            and first <= (record.last or datetime.date.max)
        }
        found = [day for day in runs if (day in back if day > first else not entry.history)]
        return min(found, default=None)


def _stay_of(entry: Move, found: Iterable[Stay]) -> Stay | None:
    return next((s for s in found if s.entry is entry), None)


@dataclass
class _Shown:
    """A row, what it says, and what it may give up to the meter's others."""

    key: RowKey
    timeline: Timeline
    held: RowState | None
    state: RowState | None = None  # None: nothing to write, the core keeps what it holds
    entry: Move | None = None
    first: bool = False  # written ACTIVE before it reads leaving, or ended

    @property
    def tracked(self) -> bool:
        seen = self.state or self.held
        return seen is not None and seen.tracked

    @property
    def to_come(self) -> bool:
        """An entry not in force, shown pending or authorised."""
        return (
            self.entry is not None
            and self.entry.standing != Standing.IN_FORCE
            and self.state is not None
            and self.state.tracked
        )


def rows_of(
    timelines: Sequence[Sequence[Move]],
    current: Mapping[RowKey, Episode],
    priors: Mapping[RowKey, RowState],
    *,
    on: datetime.date,
    waiting: Sequence[Sequence[Days]] = (),
) -> dict[RowKey, RowState | None]:
    """What each row of ONE meter says. ``timelines``: its moves, one sequence
    per operation; ``current``: the core's rows; ``priors``: the active row an
    exit found when it was filed (what a row of history goes back to); ``on``:
    the day it is read for; ``waiting``: per timeline, the days of the meter's
    records the CRM still has waiting. None: nothing to write."""
    shown: list[_Shown] = []
    for index, moves in enumerate(timelines):
        timeline = Timeline.of(moves, waiting[index] if index < len(waiting) else ())
        for key in dict.fromkeys(m.row for m in moves):
            was = RowState.of(current[key]) if key in current else None
            shown.append(_show(_Shown(key, timeline, was), priors.get(key)))
    _separate(shown, on)
    return {row.key: row.state for row in shown}


# -- one row -----------------------------------------------------------------------


def _show(row: _Shown, prior: RowState | None) -> _Shown:
    moves, held = row.timeline.moves, row.held
    entries = [m for m in moves if m.entering and m.row == row.key]
    exits = [m for m in moves if not m.entering and m.row == row.key]
    if not entries:
        return row
    # One, but for the entries of an old procedure: its row is the last one's.
    entry = max(entries, key=lambda m: (m.live, m.order))
    if any(m.history and m.order > entry.order for m in exits):
        return row  # ended before this engine: the core's row is the last word
    if entry.history and (held is None or not (held.tracked or held.status in _IN)):
        return row
    row.entry = entry
    stay = _stay_of(entry, row.timeline.now)
    if stay is not None and (stay.by is None or not stay.by.reached):
        _in_force(row, stay, exits, prior)
    elif stay is not None:
        _over(row, stay)
    elif entry.standing == Standing.IN_FORCE:
        by = ruling(in_force(moves), entry.day) if entry.day is not None else None
        # No dates: a day it had would hide, for the CRM's reader, the row that
        # holds the meter on it.
        row.state = RowState(RegulatoryStatus.WITHDRAWN, ref=_ref(by, entry, moves))
    elif entry.live:
        _to_come(row, entry, exits)
    elif entry.shows == RegulatoryStatus.WITHDRAWN and held is None:
        pass  # the core never heard of it
    elif entry.shows is not None:
        row.state = RowState(entry.shows, ref=entry.ref)
    return row


def _in_force(row: _Shown, stay: Stay, exits: Sequence[Move], prior: RowState | None) -> None:
    """The row of a stay in force: in progress, or to begin."""
    entry, start, held, timeline = stay.entry, stay.start, row.held, row.timeline
    live = [m for m in timeline.moves if m.live]
    known, ahead = _stay_of(entry, timeline.dated), _stay_of(entry, timeline.planned)
    # A last day with a date, in force or signed, before one only planned.
    last, by = (known.end, known.by) if known is not None else (None, None)
    if by is None:
        # Planned on none of its days (``ahead`` None): taken back, or replaced
        # on its own first day, on a day nobody knows yet.
        by = ahead.by if ahead is not None else ruling(live, start)
    leaves = ahead is None or ahead.end is not None or last is not None
    if not leaves:
        # An exit without a day (an older core): it moves the row it was filed
        # against, some day.
        undated = [m for m in exits if m.live and m.expected is None and m.order > entry.order]
        if undated:
            by, leaves = undated[-1], True
    if not entry.reached:
        if ahead is None:
            row.state = RowState(
                RegulatoryStatus.LEAVING, None, None, _ref(by, entry, timeline.moves)
            )
            return
        # Its last day once an exit is planned, even in a draft: nothing else
        # on the row says one is.
        row.state = RowState(RegulatoryStatus.AUTHORIZED, _first(start), ahead.end, entry.ref)
        return
    if leaves:
        # Planned out on its very first day: no record of it to turn active.
        there = next((s for s in timeline.planned if s.covers(start)), None)
        if there is not None and _active_first(row, entry, start, there.end):
            return
        row.state = RowState(
            RegulatoryStatus.LEAVING, _first(start), last, _ref(by, entry, timeline.moves)
        )
    elif not entry.history:
        from_day = timeline.waits(entry, start, None) or start
        row.state = RowState(RegulatoryStatus.ACTIVE, _first(from_day), None, entry.ref)
    elif held is not None:
        again = timeline.waits(entry, start, None)
        if again or held.status == RegulatoryStatus.LEAVING or held.valid_from != _first(start):
            ref = prior.ref if prior is not None else held.ref
            row.state = RowState(RegulatoryStatus.ACTIVE, _first(again or start), None, ref)


def _over(row: _Shown, stay: Stay) -> None:
    """The row of a stay that is over."""
    if row.held is not None and row.held.status == RegulatoryStatus.ENDED:
        # It keeps the days it was given (a first day corrected afterwards:
        # see engine.known_entry), but for those the next entry takes.
        first, last = row.held.valid_from or _ALWAYS, row.held.valid_to or datetime.date.max
        taken = stay.end if stay.by is not None and stay.by.entering else None
        if taken is not None and first <= taken < last:
            row.state = replace(row.held, valid_to=taken)
        return
    if _active_first(row, stay.entry, stay.start, stay.end):
        return
    ref = _ref(stay.by, stay.entry, row.timeline.moves)
    row.state = RowState(RegulatoryStatus.ENDED, _first(stay.start), stay.end, ref)


def _active_first(
    row: _Shown, entry: Move, start: datetime.date, until: datetime.date | None
) -> bool:
    """Write the row ACTIVE, ``until`` the last day it is planned to have,
    before what it is to read: a record of these days still waits."""
    day = row.timeline.waits(entry, start, until)
    if day is None:
        return False
    active = RowState(RegulatoryStatus.ACTIVE, _first(day), until, entry.ref)
    if row.held == active:
        return False
    row.state, row.first = active, True
    return True


def _to_come(row: _Shown, entry: Move, exits: Sequence[Move]) -> None:
    """The row of an entry not in force yet."""
    if entry.shows is None:
        return
    if entry.shows not in _TRACKED:
        row.state = RowState(entry.shows, ref=entry.ref)
        return
    after = [m for m in exits if m.live and m.order > entry.order]
    if after:
        days = [(m.day - _DAY, m) for m in after if m.day is not None]
        last, by = min(days, key=lambda d: d[0]) if days else (None, after[-1])
        if last is not None and entry.day is not None and last < entry.day:
            last = None
        # No first day: it was never active.
        row.state = RowState(RegulatoryStatus.LEAVING, None, last, _ref(by, entry, after))
        return
    signed = entry.day if entry.shows == RegulatoryStatus.AUTHORIZED else None
    row.state = RowState(entry.shows, signed, None, entry.ref)


def _first(day: datetime.date) -> datetime.date | None:
    return None if day == _ALWAYS else day


def _ref(by: Move | None, entry: Move, moves: Sequence[Move]) -> str | None:
    """The procedure a row that ends points at: its exit's, else its own. When
    an entry of another row ends it (a step moved: its take-back and its new
    day together), the exit between the two, unless that one was taken back on
    its own day (a deleted exit ends nothing)."""
    if by is not None and by.entering:
        by = _exit_between(entry, by, moves)
    return by.ref if by is not None and by.ref is not None else entry.ref


def _exit_between(entry: Move, follows: Move, moves: Sequence[Move]) -> Move | None:
    until = max(entry.expected or _ALWAYS, follows.expected or _ALWAYS)
    between = [
        m
        for m in moves
        if m.live
        and entry.order < m.order <= follows.order
        and m.expected is not None
        and m.expected <= until
    ]
    exits = [
        m
        for m in between
        if not m.entering
        and not any(b.entering and b.own == m.own and b.order > m.order for b in between)
    ]
    return max(exits, key=lambda m: m.order) if exits else None


# -- one row per day -----------------------------------------------------------------


def _separate(shown: Sequence[_Shown], on: datetime.date) -> None:
    if sum(row.tracked for row in shown) < 2:
        return
    to_come = [row for row in shown if row.to_come]
    if any(row.first for row in shown):
        for row in to_come:
            _let_pass(row, [o.state for o in shown if o.state and o.tracked and not o.to_come])
        return
    for row in to_come:
        _take_planned_days(row, on)


def _let_pass(row: _Shown, written: Sequence[RowState]) -> None:
    """A row to come, for the time of a write that turns records active: planned
    again right after, it is not written, but steps aside where the core has it
    on a day of theirs."""
    held = row.held
    if held is not None and held.tracked and any(overlap(held, state) for state in written):
        _step_aside(row)
    else:
        row.state = None


def _take_planned_days(row: _Shown, on: datetime.date) -> None:
    entry, state = row.entry, row.state
    if entry is None or state is None:
        return
    ahead = _stay_of(entry, row.timeline.planned)
    if ahead is None:
        # Another move is to rule on all its days, or it has none yet.
        _step_aside(row)
    elif entry.day is None and ahead.start <= on and any(s.covers(on) for s in row.timeline.now):
        _step_aside(row)  # not signed yet: the row in force has them
    else:
        row.state = replace(state, valid_from=ahead.start, valid_to=ahead.end)


def _step_aside(row: _Shown) -> None:
    ref = row.entry.ref if row.entry is not None else None
    row.state = RowState(RegulatoryStatus.LEAVING, None, None, ref)


def overlap(one: RowState, two: RowState) -> bool:
    return (one.valid_from or _ALWAYS) <= (two.valid_to or datetime.date.max) and (
        two.valid_from or _ALWAYS
    ) <= (one.valid_to or datetime.date.max)
