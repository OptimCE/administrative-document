"""What can happen to a meter while its baseline waits for an answer, and what
each case should come to. No engine here, nor anything that imports it: these
are the rules the engine is checked against (``test_baseline_matrix.py``).

``correction_space`` plays every correction of a meter whose steps the annexe
filed itself. Here the first steps are older than the annexe: the photo of the
baseline finds the meter there, or gone since the last period, and a manager
says what the GRD knows of it. The CRM announces other steps meanwhile, and the
answer may come at any moment.

A shape is what the photo **found**, the **answer**, and a list of **acts** in
the CRM: another step planned, one moved within its neighbours, one deleted, the
meter deleted. The acts are not a list somebody thought of: they are every one
the CRM allows, up to a length (``shapes``). ``Crm`` turns them into the events
crm-backend emits (``membership-events.ts``: for each correction, the steps
taken back from the last to the first changed one, then announced again).

A manager may mark the drafts as sent while the baseline waits, and one may even
be in force before the answer: an act too (``SENDS``), between two of the CRM's
or after them.

What each should come to:

- **the lines** the drafts hold are the difference between what the GRD has (the
  answer says it of the photo's step, what was sent of the others) and the
  meter's steps in the CRM at the end (``lines``): a step it does not have; for
  one it has on another day, its take-back and its new day; for one the CRM has
  no more, its take-back. A step of the photo the CRM announced nothing of is
  told without a day, as the manager answered it. One whose new day was sent
  before the answer is with the GRD, whatever the answer;
- **where the meter is** on a day (``stands``): before anything takes effect,
  where the GRD had it; from that day on, where what is in force puts it; once
  the last drafts are, where the CRM has it;
- **what its member is told** (``arrives``): each day it comes in.

None depends on when the answer came, but for the lines a sending took away.
"""

from __future__ import annotations

import copy
import datetime
import itertools
import os
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from tests.engine.correction_space import only_named

D = datetime.date
ONE = datetime.timedelta(days=1)
TODAY = D(2026, 11, 2)  # the day of the tests' world (checked in the matrix)
SINCE = D(2025, 6, 1)  # the first day of the meter's stay, for the CRM
GONE = D(2026, 10, 12)  # its first day out, when the photo finds it gone
SHIFT = 5

#: The days of the steps planned after the photo, by axis: all after the drafts
#: take effect (about four weeks after they are signed), the first before, or
#: the first gone by already.
AXES: dict[str, tuple[int, ...]] = {
    "ahead": (60, 90, 120),
    "across": (10, 60, 90),
    "past": (-10, 60, 90),
}
OTHER = {"in": "out", "out": "in"}

THERE = ("active", "active-dated", "not_notified", "in_progress")
LEFT = ("ended", "ended-dated", "not_notified", "in_progress")

#: What a manager does with the drafts while the baseline may still wait: mark
#: them as sent, or that and all it takes to be in force the same day.
SENDS = ("sent", "force")

#: One event: (direction, day, reason, correction, is it the last one). A
#: known entry carries the day it was on instead; a sending, its name alone.
Event = tuple
Act = tuple


@dataclass(eq=False)
class Own:
    """A step of the meter in the CRM."""

    direction: str
    day: D
    photo: D | None = None  # its day when the photo was taken; None: planned since
    said: bool = False  # announced since, moved or not: its day is known
    grd: D | None = None  # its day in what was sent since the photo


@dataclass
class Crm:
    """The meter's steps in one operation, in, out, in…"""

    steps: list[Own]
    axis: str
    planned: int = 0
    corrections: int = 0
    dropped: list[Own] = field(default_factory=list)
    erased: bool = False
    #: What was sent once the meter was deleted: "out", or "nothing" for an entry
    #: nobody was told of, gone with it.
    settled: str = ""
    #: The first day of what is in force before the end, each on its own at least.
    took: D = D.max

    def acts(self, *, known: bool) -> Iterator[Act]:
        """What the CRM lets its user do now. ``known``: putting the day of the
        first entry right may tell nobody."""
        if self.erased:
            return
        if self.planned < len(AXES[self.axis]) and self._next() > self.steps[-1].day:
            yield ("plan",)
        for i, step in enumerate(self.steps):
            for shift in (-SHIFT, SHIFT):
                if self._fits(i, step.day + shift * ONE):
                    yield ("move", i, shift)
                    if known and i == 0:
                        yield ("known", i, shift)
            if step.day > TODAY:
                yield ("drop", i)
        if self.steps[-1].direction == "in":
            yield ("erase",)

    def _next(self) -> D:
        return TODAY + AXES[self.axis][self.planned] * ONE

    def _fits(self, i: int, day: D) -> bool:
        """Between its neighbours, and not put off to come once it has begun."""
        before = self.steps[i - 1].day if i else D.min
        after = self.steps[i + 1].day if i + 1 < len(self.steps) else D.max
        return before < day < after and not (self.steps[i].day <= TODAY < day)

    def do(self, act: Act) -> list[Event]:
        """The events crm-backend emits for it."""
        name = act[0]
        if name in SENDS:
            return [(name,)]
        if name == "plan":
            step = Own(OTHER[self.steps[-1].direction], self._next())
            self.steps.append(step)
            self.planned += 1
            return [(step.direction, step.day, "configuration", None, True)]
        if name == "erase":
            # The meter and its history are gone: it leaves today.
            self.erased = True
            return [("out", TODAY, "meter_deleted", None, True)]
        was = [(s.direction, s.day) for s in self.steps]
        step = self.steps[act[1]]
        if name == "drop":
            # The record before it takes its days: the step after it goes too.
            gone = self.steps[act[1] : act[1] + 2]
            self.steps = [s for s in self.steps if s not in gone]
            self.dropped += gone
            return self._corrected(was, "configuration_deleted")
        previous, step.day = step.day, step.day + act[2] * ONE
        if name == "known":
            # What the GRD has, had a wrong day in the CRM: nobody is told.
            step.photo = step.day
            self.corrections += 1
            return [("in", step.day, "known", str(self.corrections), previous)]
        return self._corrected(was, "configuration")

    def _corrected(self, was: Sequence[tuple[str, D]], reason: str) -> list[Event]:
        """One correction: everything from the first step that changed is taken
        back, the latest first, then announced again as it is now."""
        now = [(s.direction, s.day) for s in self.steps]
        same = 0
        while same < min(len(was), len(now)) and was[same] == now[same]:
            same += 1
        self.corrections += 1
        for step in self.steps[same:]:
            step.said = True
        sent = [(OTHER[way], day, "configuration_deleted") for way, day in reversed(was[same:])]
        sent += [(way, day, reason) for way, day in now[same:]]
        name = str(self.corrections)
        return [(*step, name, n == len(sent)) for n, step in enumerate(sent, 1)]


@dataclass(frozen=True)
class Shape:
    found: str  # "there", "gone" (or "gone~": the annexe knows no day it came in)
    answer: str
    axis: str
    acts: tuple[Act, ...]
    #: The operation's own request is not notified either, and takes its meters.
    request: bool = False
    #: The photo is taken by the first event itself: the CRM is ahead of it.
    late: bool = False

    @property
    def name(self) -> str:
        acts = "_".join("".join(str(part) for part in act) for act in self.acts)
        how = ("+request" if self.request else "") + ("+late" if self.late else "")
        return f"{self.found}{how}_{self.answer}_{self.axis}_{acts}"

    def crm(self) -> Crm:
        steps = [Own("in", SINCE, SINCE)]
        if self.found != "there":
            steps.append(Own("out", GONE, GONE))
        return Crm(steps, self.axis)

    def played(self) -> tuple[Crm, list[Event]]:
        """The CRM at the end, and all it announced."""
        crm = self.crm()
        return crm, [event for act in self.acts for event in crm.do(act)]

    @property
    def earliest(self) -> int:
        """After how many events the answer may come first. crm-backend puts the
        day of an entry right and notifies nobody only while the core has the
        meter active, or knows nothing of it: with another answer than
        "active", or an exit planned, before that answer."""
        crm, told = self.crm(), 0
        for n, act in enumerate(self.acts):
            told += len(crm.do(act))
            if act[0] == "known" and (n or not self.answer.startswith("active")):
                return told
        return int(self.late)

    def sends(self) -> bool:
        """Is there something to send when the drafts are, answered or not?"""
        crm = self.crm()
        for act in self.acts:
            if act[0] in SENDS:
                return bool(self._difference(crm, answered=False))
            crm.do(act)
        return False

    @property
    def sending(self) -> tuple[str, int] | None:
        """("sent" or "force", the number of events before it), if there is one."""
        crm, told = self.crm(), 0
        for act in self.acts:
            if act[0] in SENDS:
                return act[0], told
            told += len(crm.do(act))
        return None

    # -- what it should come to ---------------------------------------------------

    @property
    def told(self) -> frozenset[str]:
        """The directions of the photo's steps the GRD has, says the answer."""
        if self.found == "there":
            return frozenset() if self.answer == "not_notified" else frozenset({"in"})
        return frozenset({"in"} if self.answer == "not_notified" else {"in", "out"})

    def _has(self, step: Own, *, answered: bool = True) -> D | None:
        """The day the GRD has the step on. Before the answer, what is filed
        counts on it for a step of the photo."""
        if step.grd is None and (step.direction in self.told or not answered):
            return step.photo
        return step.grd

    def _difference(self, crm: Crm, *, answered: bool = True) -> list[tuple[str, D | None]]:
        """What is to be told of the CRM as it is, take-back and new day
        included."""
        found: list[tuple[str, D | None]] = []
        last = crm.steps[-1]
        for step in (*crm.steps, *crm.dropped):
            if crm.settled and step is last:
                continue
            has = self._has(step, answered=answered)
            there = step in crm.steps
            if has is not None and (step.day != has or not there):
                found.append((OTHER[step.direction], has))
                has = None
            if there and has is None:
                found.append((step.direction, _told_on(step)))
        if crm.erased and not crm.settled:
            # An entry nobody was told of goes with its meter; else it leaves.
            if ("in", _told_on(last)) in found:
                found.remove(("in", _told_on(last)))
            else:
                found.append(("out", TODAY))
        return sorted(found, key=_by_day)

    def _ends(self, at: int) -> tuple[Crm, Crm | None]:
        """The CRM at the end, with what the GRD was sent of each step, the
        answer given after ``at`` events; and as it was once what was sent
        meanwhile took effect."""
        crm, told, then = self.crm(), 0, None
        for act in self.acts:
            if act[0] in SENDS:
                answered = at <= told
                lines = self._difference(crm, answered=answered)
                for step in crm.steps:
                    if self._has(step, answered=answered) != step.day:
                        step.grd = step.day
                if crm.erased:
                    crm.settled = "out" if ("out", TODAY) in lines else "nothing"
                if act[0] == "force" and lines:
                    crm.took = min(max(TODAY, day or TODAY) for _way, day in lines)
                    then = copy.deepcopy(crm)
            told += len(crm.do(act))
        return crm, then

    def lines(self, at: int = 0) -> list[tuple[str, D | None]]:
        """What the drafts are to hold in the end, the answer given after ``at``
        events."""
        return self._difference(self._ends(at)[0])

    def stands(self, day: D, at: int, first: D, effect: D) -> bool:
        """Is the meter in the operation on ``day``, for the GRD: what was in
        force before the end took effect on ``first``, the rest on
        ``effect``?"""
        crm, then = self._ends(at)
        if day >= effect:
            return _is_in(crm, crm.steps, day, out=("out", TODAY) in self._difference(crm))
        if then is None or day < first:
            return self._stood(day)
        in_force = []
        for step in then.steps:
            if step.grd is None and step is then.steps[self._question]:
                if self.answer == "in_progress" or self._has(step) is None:
                    continue  # with the GRD, or in a draft: it takes effect later
                if self.answer == "ended":
                    step = Own("out", min(TODAY + ONE, then.took))  # ``_stood``, out by then
            in_force.append(step)
        return _is_in(then, in_force, day)

    @property
    def _question(self) -> int:
        """Which of the photo's steps the baseline asks about."""
        return 0 if self.found == "there" else 1

    def arrives(self, days: Iterable[D], at: int, first: D, effect: D) -> set[D]:
        """The days a member is told that the meter is in the operation: those
        it comes into it, once something is in force. Said gone with no date,
        it was out before that, whatever day its row ends on. An exit in force
        taken back is no news: they were told of the entry it had ended."""
        begins = min(first, effect)
        crm, then = self._ends(at)
        back = min(effect, then.took) if then is not None else effect
        moved_since = {s.day for s in then.steps} if then is not None else set()

        def is_in(day: D) -> bool:
            gone = self.answer == "ended" and day < back
            return not gone and self.stands(day, at, first, effect)

        ended = [s for s in crm.dropped if s.direction == "out" and s.grd is not None]
        entered = [s.day for s in crm.steps if s.direction == "in" and s.day <= effect]
        there = max(entered, default=effect)  # the entry the meter is in by
        back_again = any(there < s.day <= effect and is_in(s.day - ONE) for s in ended)
        return {
            day
            for day in {first, effect, *days, *moved_since}
            if begins <= day < D.max and is_in(day) and not is_in(day - ONE)
            if not (day == effect and back_again)
        }

    def unsaid(self, at: int) -> D | None:
        """The day nobody can place the meter: said gone with no date, its row
        lasts to the day of the answer, and what is in force since took effect
        on that very day. An answer given after that knows better."""
        if self.answer != "ended" or self.sending is None or self.sending[0] != "force":
            return None
        return TODAY if at <= self.sending[1] else None

    def _stood(self, day: D) -> bool:
        """Before anything the drafts say: what the GRD had. What is with it
        already takes effect with them."""
        if self.found == "there":
            return self.answer.startswith("active")
        if self.answer == "ended":
            return day <= TODAY  # the day of the answer, for want of another
        return day < GONE if self.answer == "ended-dated" else True


def _is_in(crm: Crm, steps: Sequence[Own], day: D, *, out: bool = False) -> bool:
    """Where these steps have the meter on ``day``. ``out``: its deletion is
    told, or was."""
    if crm.erased:
        if out or crm.settled == "out":
            return day < TODAY and _is_in(Crm(list(steps), crm.axis), steps, day)
        steps = [s for s in steps if s is not crm.steps[-1]]
    there = [s.direction for s in steps if s.day <= day]
    return bool(there) and there[-1] == "in"


def _told_on(step: Own) -> D | None:
    return step.day if step.photo is None or step.said else None


def _by_day(line: tuple[str, D | None]) -> tuple:
    return line[1] or D.min, line[0]


def shapes(length: int = 2) -> Iterator[Shape]:
    """Every shape of up to ``length`` acts, and of one more when the first is a
    step planned."""
    for found, answers in (("there", THERE), ("gone", LEFT), ("gone~", LEFT)):
        for axis, answer in itertools.product(AXES, answers):
            for acts in _sequences(Shape(found, answer, axis, ()), length, known=True):
                if axis != "ahead" and ("plan",) not in acts:
                    continue  # the same as ahead
                yield Shape(found, answer, axis, acts)
                if acts[0][0] in ("move", "known"):  # else the photo is the same
                    yield Shape(found, answer, axis, acts, late=True)
    for axis in AXES:
        for acts in _sequences(Shape("there", "not_notified", axis, ()), length, known=False):
            if axis == "ahead" or ("plan",) in acts:
                yield Shape("there", "not_notified", axis, acts, request=True)
    yield from _sent_before()


def _sent_before(length: int = 2) -> Iterator[Shape]:
    """The same, the drafts sent at some moment, or in force already."""
    kinds = [("there", answer, False) for answer in THERE] + [("there", "not_notified", True)]
    kinds += [("gone", answer, False) for answer in LEFT]
    for axis, (found, answer, request) in itertools.product(AXES, kinds):
        for acts in _sequences(Shape(found, answer, axis, ()), length, known=not request):
            if len(acts) > length or (axis != "ahead" and ("plan",) not in acts):
                continue
            for n, how in itertools.product(range(1, len(acts) + 1), SENDS):
                before, after = acts[:n], acts[n:]
                if any(act[0] == "known" for act in after):
                    continue  # the core has a row of the meter that is not active
                shape = Shape(found, answer, axis, (*before, (how,), *after), request)
                if shape.sends():
                    yield shape


def _sequences(shape: Shape, length: int, *, known: bool) -> Iterator[tuple[Act, ...]]:
    ahead: list[tuple[Act, ...]] = [()]
    for n in range(1, length + 2):
        longer = []
        for acts in ahead:
            crm = Shape(shape.found, shape.answer, shape.axis, acts).played()[0]
            # Once more is planned, the core has a row of the meter that is
            # not active, but for its first exit.
            first = not acts or (shape.found == "there" and acts == (("plan",),))
            for act in crm.acts(known=known and first):
                if n <= length or acts[0] == ("plan",):
                    longer.append((*acts, act))
        yield from longer
        ahead = longer


#: One shape in so many of those of two acts or more is always run; every one
#: with ``MATRIX=full``.
_STRIDE = 23
_CHUNK = 12

#: The shapes of two acts or more that showed a defect: always run.
FOUND = frozenset(
    {
        "there_not_notified_ahead_plan_plan_plan",
        "there_not_notified_ahead_plan_move05_move15",
        "there_not_notified_ahead_known0-5_move05",
        "there_not_notified_across_plan_plan_move0-5",
        "there_not_notified_across_plan_drop1_move0-5",
        "there_not_notified_past_plan_move0-5_move05",
        "there+request_not_notified_ahead_plan_plan",
        "there+request_not_notified_ahead_plan_plan_plan",
        "gone_not_notified_ahead_plan_plan_plan",
        "gone_ended_ahead_move05_plan",
        "gone_ended_ahead_move05_move05",
        "gone~_ended-dated_ahead_plan_plan",
        "there_not_notified_ahead_move0-5_sent",
        "there_in_progress_ahead_move0-5_sent",
        "there_active_ahead_move0-5_force",
        "gone_ended_past_plan_force",
        "gone_ended_ahead_plan_sent_erase",
        "gone_not_notified_ahead_plan_sent_erase",
    }
)


def batches() -> list[tuple[str, tuple[str, bool, bool, list[Shape]]]]:
    """What the matrix runs, by what the photo found."""
    full, only = os.environ.get("MATRIX") == "full", only_named()
    groups: dict[tuple[str, bool, bool], list[Shape]] = {}
    for i, shape in enumerate(shapes()):
        if only and not only(shape.name):
            continue
        if full or only or len(shape.acts) < 2 or i % _STRIDE == 0 or shape.name in FOUND:
            groups.setdefault((shape.found, shape.request, shape.late), []).append(shape)
    if only and not groups:
        raise ValueError(f"MATRIX_ONLY={os.environ['MATRIX_ONLY']}: no shape of that name")
    return [
        (
            f"{found}{'+request' * request}{'+late' * late}-{at}",
            (found, request, late, some[at : at + _CHUNK]),
        )
        for (found, request, late), some in groups.items()
        for at in range(0, len(some), _CHUNK)
    ]
