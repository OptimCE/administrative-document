"""The corrections crm-backend can send about one meter, and what each should
come to. No engine here, nor anything that imports it: these are the rules the
engine is checked against (``test_correction_matrix.py``).

``Book`` is what the product promises, in the words of its users: the steps of
a meter in the CRM (in, out, in…), what the GRD was told of each, what waits in
the draft, and what every act changes to it (a step filed, a draft sent, a
change deferred or excluded, a procedure refused, a correction). Every shape
is brought about in the engine AND in the book, act by act, and the two must
agree after each.

A shape is a **state** (one meter's timeline in one operation, 1 to 4 steps,
and where each stands), ONE correction as crm-backend emits it (a step moved
within its neighbours, or a dated record deleted), what happens next
(``then``), and when it all happens (``axis``). The states are not a list
somebody thought of: they are every one the acts of the product lead to
(``states``), each with the shortest way there.

Where a step stands, a letter each:

- ``F`` in force, ``S`` sent, ``D`` attached in the draft, ``X`` deferred in it;
- ``E`` excluded by a manager, ``R`` refused, ``L`` in a procedure that lapsed,
  ``C`` on a cancelled one: the GRD was never told, or told no;
- ``e`` excluded because the step it answers, in another procedure, was refused;
- ``-`` skipped: the step after one the GRD was never told changes nothing for
  it (the comeback of a meter whose exit was excluded).

The rule behind the last two: the draft holds only what changes something for
the GRD (``Book._tidy``).

A dot between two equal letters: not the same procedure (``FF`` one, ``F.F``
two); ``~2``: the same letters again, their procedures shared otherwise;
``~b1``: the same letters and procedures, come about otherwise (the last step
sent before the first ones).

What is left out is counted (``left_out``, pinned by the matrix), so that a
change here that loses shapes fails a test.
"""

from __future__ import annotations

import copy
import datetime
import functools
import os
from collections import Counter
from collections.abc import Callable, Hashable, Iterator, Sequence
from dataclasses import dataclass, field, replace

D = datetime.date
ONE = datetime.timedelta(days=1)
DAY = D(2026, 11, 2)  # the day of the tests' world (checked in the matrix)
GAP = 30
SHIFT = 10  # a move within its neighbours
INITIAL = DAY - 160 * ONE  # the entry of a timeline that starts with an exit

#: The first step's day, and is the correction late (after what is in force
#: took effect)? A procedure takes effect about four weeks after it is signed.
AXES: dict[str, tuple[int, bool]] = {
    "ahead": (150, False),
    "begun": (150, True),
    "past": (-100, False),
    "across": (10, False),
    "across-begun": (10, True),
}

Step = tuple[str, D]  # ("in" or "out", its own day)
Act = tuple  # ("send",), ("defer", step), ("refuse", procedure)…
OTHER = {"in": "out", "out": "in"}

_CLOSED = frozenset({D(2026, 12, 25), D(2026, 12, 28), D(2027, 1, 1)})


def takes_effect(signed: D) -> D:
    """The fake regulator's rule: 20 working days after the signature."""
    day, left = signed, 20
    while left:
        day += ONE
        left -= day.weekday() < 5 and day not in _CLOSED
    return day


def _standing(steps: Sequence[Step], day: D) -> str:
    """Where these steps, in the order of their days, have the meter that day."""
    there = [direction for direction, on in sorted(steps, key=lambda s: s[1]) if on <= day]
    return there[-1] if there else "out"


# -- the book ------------------------------------------------------------------------


@dataclass(eq=False)
class Own:
    """A step of the meter in the CRM, and what the GRD hears of it."""

    direction: str
    day: D
    #: The day the GRD has it on: another than its own while a correction
    #: waits in the draft, or when one never reached the GRD.
    grd: D | None = None
    #: The day the GRD will have it on once the draft is sent; None: never told.
    told: D | None = None
    held: bool = False  # what the draft says of it is deferred
    why: str = ""  # never told: "-", or the letter of what put it down
    along: bool = False  # put down with the step before it, not for itself
    where: int = -1  # the procedure it was put down in
    filed: tuple[int, int] = (0, 0)  # when its take-back and itself were filed

    @property
    def step(self) -> Step:
        return (self.direction, self.day)


@dataclass(eq=False)
class Gone:
    """A step the GRD has and the CRM no more: to take back."""

    direction: str
    grd: D
    record: int  # the deletion: it takes the two steps of a record at once
    held: bool = False
    filed: int = 0


@dataclass(eq=False)
class Told:
    """One change the GRD received: a step, or the take-back of one."""

    meter: int
    direction: str
    day: D
    procedure: int
    of: Own | Gone | None = None
    replaces: D | None = None  # the day the GRD had the step on before
    #: The change it takes back: refused, it takes back nothing.
    takes: Told | None = None
    known: bool = False  # an entry whose day alone was put right: no effect date
    announced: D | None = None  # then, the day its member was told


@dataclass(eq=False)
class Change:
    """One change waiting in the draft."""

    meter: int
    direction: str
    day: D
    of: Own | Gone
    back: bool
    filed: int

    @property
    def held(self) -> bool:
        return self.of.held


@dataclass
class Procedure:
    state: str = "draft"  # draft, sent, refused, lapsed, cancelled
    effect: D | None = None  # signed: the day it takes effect


@dataclass
class Book:
    """The meters of one operation (one, or two in the same procedures)."""

    meters: list[list[Own]] = field(default_factory=lambda: [[]])
    told: list[Told] = field(default_factory=list)
    gone: list[tuple[int, Gone]] = field(default_factory=list)
    #: Steps the GRD keeps although their record is deleted: the manager
    #: excluded the deletion, or the GRD refused it.
    kept: list[tuple[int, Step]] = field(default_factory=list)
    #: Steps the GRD has and the CRM no more, that change nothing for it (the
    #: exit of an entry it refused): not taken back, as long as they do not.
    strays: list[tuple[int, Step]] = field(default_factory=list)
    procedures: list[Procedure] = field(default_factory=list)
    clock: int = 0

    # -- reading ----------------------------------------------------------------

    @property
    def draft(self) -> int | None:
        return next((n for n, p in enumerate(self.procedures) if p.state == "draft"), None)

    def waiting(self, meter: int | None = None) -> list[Change]:
        """What the draft holds, in the order it was filed."""
        found = []
        for m, owns in enumerate(self.meters):
            for own in owns:
                if own.told is None or own.told == own.grd:
                    continue
                if own.grd is not None:
                    back = OTHER[own.direction]
                    found.append(Change(m, back, own.grd, own, True, own.filed[0]))
                found.append(Change(m, own.direction, own.told, own, False, own.filed[1]))
        found += [Change(m, OTHER[g.direction], g.grd, g, True, g.filed) for m, g in self.gone]
        return sorted((c for c in found if meter in (None, c.meter)), key=lambda c: c.filed)

    def view(
        self, meter: int, *, apart: bool = False, but: Own | Gone | Step | None = None
    ) -> list[Step]:
        """The meter's steps for the GRD once the draft is sent; ``apart``: once
        what is not deferred is; ``but``: without that one."""
        steps = [step for m, step in self.kept if m == meter]
        steps += [step for m, step in self.strays if m == meter and step is not but]
        for own in self.meters[meter]:
            day = own.grd if apart and own.held else own.told
            if day is not None and own is not but:
                steps.append((own.direction, day))
        if apart:
            held = [g for m, g in self.gone if m == meter and g.held and g is not but]
            steps += [(g.direction, g.grd) for g in held]
        return sorted(steps, key=lambda s: s[1])

    def _changes_nothing(self, meter: int, step: Step, *, apart: bool = False) -> bool:
        """Is the meter already, just before its day, where the step puts it?"""
        return step[0] == _standing(self.view(meter, apart=apart), step[1] - ONE)

    def _idle(self, meter: int, step: Own | Gone) -> bool:
        """Did this step, which the GRD has, change nothing for it: the entry
        of a meter already in, the exit of one that never came?"""
        there = [s for m, s in (*self.kept, *self.strays) if m == meter]
        there += [(g.direction, g.grd) for m, g in self.gone if m == meter and g is not step]
        for own in self.meters[meter]:
            if own.grd is not None and own is not step:
                there.append((own.direction, own.grd))
        assert step.grd is not None
        return step.direction == _standing(there, step.grd - ONE)

    def _useless(self, meter: int, step: Own | Gone, *, apart: bool = False) -> bool:
        """Would taking back this step, which the GRD has, tell it nothing? It
        changed nothing, and without it the meter is there all the same."""
        assert step.grd is not None
        without = self.view(meter, apart=apart, but=step)
        return self._idle(meter, step) and step.direction == _standing(without, step.grd)

    def _tidy(self, letter: str) -> None:
        """The draft holds only what changes something for the GRD."""
        for meter in range(len(self.meters)):
            while self._tidied(meter, letter):
                pass

    def _tidied(self, meter: int, letter: str) -> bool:
        for m, stray in self.strays:
            if m == meter and stray[0] != _standing(self.view(m, but=stray), stray[1]):
                self.strays = [s for s in self.strays if s[1] is not stray]
                self.gone.append((m, Gone(*stray, self._tick(), filed=self._tick())))
                return True
        for m, gone in self.gone:
            if m == meter and self._useless(m, gone):
                self.gone = [g for g in self.gone if g[1] is not gone]
                self.strays.append((m, (gone.direction, gone.grd)))
                return True
        for own in self.meters[meter]:
            if own.told is None or own.told == own.grd:
                continue
            if own.grd is not None:
                if not self._useless(meter, own):
                    continue
                self.strays.append((meter, (own.direction, own.grd)))
            elif own.direction != _standing(self.view(meter, but=own), own.told - ONE):
                continue
            own.grd = own.told = None
            own.held, own.why, own.along = False, letter, letter != "-"
            return True
        return False

    def _tick(self) -> int:
        self.clock += 1
        return self.clock

    # -- a step is filed ----------------------------------------------------------

    def file(self, direction: str, day: D) -> None:
        """The next step of every meter. One that changes nothing for the GRD
        is skipped."""
        for meter, owns in enumerate(self.meters):
            own = Own(direction, day)
            if self._changes_nothing(meter, (direction, day)):
                own.why = "-"
            else:
                own.told, own.filed = day, (0, self._tick())
            owns.append(own)
        self._tidy("-")
        self._settle()

    def _settle(self) -> None:
        """After every act. A step of the draft that, what is deferred apart,
        would tell the GRD nothing (the comeback of a meter whose exit waits,
        the exit of one whose entry does) waits too. A draft is opened for what
        waits, and cancelled once empty."""
        for meter, owns in enumerate(self.meters):
            for own in owns:
                if own.told in (None, own.grd) or own.held:
                    continue
                if own.grd is not None:
                    own.held = self._useless(meter, own, apart=True)
                elif own.told is not None:
                    own.held = self._changes_nothing(meter, (own.direction, own.told), apart=True)
        for meter, gone in self.gone:
            gone.held = gone.held or self._useless(meter, gone, apart=True)
        if self.waiting() and self.draft is None:
            self.procedures.append(Procedure())
        elif not self.waiting() and self.draft is not None:
            self.procedures[self.draft].state = "cancelled"

    # -- a manager's acts -----------------------------------------------------------

    def bound(self, change: Change) -> list[Own | Gone]:
        """The steps that go with a change of the draft: the two of a deleted
        record; the corrected step whole, alone; for any other, the next change
        filed, when it answers it."""
        found = self._with_record(change.of)
        if len(found) > 1 or (isinstance(change.of, Own) and change.of.grd is not None):
            return found
        after = [c for c in self.waiting(change.meter) if c.filed > change.filed]
        if after and after[0].direction != change.direction:
            found += self._with_record(after[0].of)
        return found

    def _with_record(self, of: Own | Gone) -> list[Own | Gone]:
        if isinstance(of, Own):
            return [of]
        return [g for _m, g in self.gone if g.record == of.record]

    def defer(self, change: Change) -> None:
        for one in self.bound(change):
            one.held = True
        self._settle()

    def exclude(self, change: Change) -> None:
        self._put_down(self.bound(change), "E")
        self._tidy("-")
        self._settle()

    def _put_down(self, steps: Sequence[Own | Gone], letter: str) -> None:
        """What the draft says of these steps is never told: each stays, for
        the GRD, as it has it."""
        for meter, owns in enumerate(self.meters):
            previous = False  # was the step before put down in the same act?
            for own in owns:
                down = any(own is s for s in steps)
                if down:
                    own.told, own.held, own.where = own.grd, False, self.draft or 0
                    own.why, own.along = letter, previous
                previous = down and own.grd is None
            self.kept += [
                (m, (g.direction, g.grd)) for m, g in self.gone if m == meter and g in steps
            ]
        self.gone = [(m, g) for m, g in self.gone if g not in steps]

    def send(self) -> None:
        """What is attached goes to the GRD; what is deferred, to the next
        draft, waiting for nothing any more."""
        draft = self.draft
        assert draft is not None
        for change in self.waiting():
            if change.held:
                continue
            told = Told(change.meter, change.direction, change.day, draft, change.of)
            if change.back:
                told.takes = [
                    t
                    for t in self.told
                    if (t.meter, t.day) == (change.meter, change.day)
                    and t.direction != change.direction
                ][-1]
            if isinstance(change.of, Own):
                told.replaces = change.of.grd if not change.back else None
            elif change.back:
                told.replaces = change.of.grd
            self.told.append(told)
        for own in [own for owns in self.meters for own in owns if not own.held]:
            own.grd = own.told
        self.gone = [(m, g) for m, g in self.gone if g.held]
        self._next_draft("sent")

    def cancel(self) -> None:
        """What is attached is put down, with the deferred step answering it."""
        down: list[Own | Gone] = []
        for change in self.waiting():
            if not change.held:
                down += [change.of, *self.bound(change)]
        self._put_down(down, "C")
        self._next_draft("cancelled")

    def _next_draft(self, state: str) -> None:
        draft = self.draft
        assert draft is not None
        self.procedures[draft].state = state
        for change in self.waiting():  # filed again, in the order they had
            if isinstance(change.of, Gone):
                change.of.filed = self._tick()
            else:
                back, own = change.of.filed
                change.of.filed = (self._tick(), own) if change.back else (back, self._tick())
        for change in self.waiting():
            change.of.held = False
        self._tidy("-")
        self._settle()

    # -- the GRD's answers ------------------------------------------------------------

    def sign(self, procedure: int, today: D) -> D:
        effect = takes_effect(today)
        self.procedures[procedure].effect = effect
        return effect

    def refuse(self, procedure: int, letter: str = "R") -> None:
        """Refused, or lapsed: the GRD has each step as it had it before. What
        waits in the draft for a step it never had tells it nothing: put down
        with it."""
        self.procedures[procedure].state = "refused" if letter == "R" else "lapsed"
        gone = [t for t in self.told if t.procedure == procedure]
        self.told = [t for t in self.told if t.procedure != procedure]
        for told in self.told:
            # The next correction left already: it takes back the refused one,
            # and the GRD keeps the step of before that one.
            if told.takes in gone and told.takes is not None and told.takes.replaces:
                self.strays.append((told.meter, (told.takes.direction, told.takes.replaces)))
        for owns in self.meters:
            previous = False  # was the step before put down by this answer?
            for own in owns:
                refused = self._refused(own, gone)
                if refused is None:
                    previous = previous and own.told is None
                    continue
                if own.told == own.grd:  # no later correction waits
                    own.told = refused.replaces
                    own.why, own.along, own.where = letter, previous, procedure
                own.grd = refused.replaces
                previous = own.told is None
        for meter, step in list(self.gone):  # to take back what the GRD refuses
            refused = self._refused(step, gone)
            if refused is None:
                continue
            if refused.replaces is None:
                self.gone.remove((meter, step))
            else:
                step.grd = refused.replaces
        self.kept += [  # the deletion itself is refused
            (t.meter, (t.of.direction, t.of.grd))
            for t in gone
            if isinstance(t.of, Gone) and t.direction != t.of.direction and t.day == t.of.grd
        ]
        self._tidy("e")
        self._settle()

    def _refused(self, of: Own | Gone, gone: Sequence[Told]) -> Told | None:
        """The refused change that put the step where the GRD has it. When a
        later procedure moved it since, that one moves it from further back."""
        refused = next((t for t in gone if t.of is of and t.direction == of.direction), None)
        if refused is None or of.grd == refused.day:
            return refused
        for told in self.told:
            if told.of is of and told.replaces == refused.day:
                told.replaces = refused.replaces
        return None

    # -- a correction -------------------------------------------------------------------

    def correct(self, meter: int, kind: str, k: int, delta: int) -> None:
        """Step ``k`` moved by ``delta`` days; or the record it begins deleted:
        the step and the next one are no more (the record before runs on).

        The GRD should be told the corrected timeline, less what stays out: a
        step put down while its day stands, and one that went along with the
        step before it while that one stands, untold."""
        owns = self.meters[meter]
        before = {id(own): owns[i - 1] if i else None for i, own in enumerate(owns)}
        if kind == "delete":
            record = self._tick()
            for own in reversed(owns[k : k + 2]):
                if own.grd is not None:
                    gone = Gone(own.direction, own.grd, record, filed=self._tick())
                    self.gone.append((meter, gone))
                    for told in self.told:
                        if told.of is own:
                            told.of = gone
            del owns[k : k + 2]
        else:
            moved = owns[k]
            waits = moved.told != moved.grd
            moved.day += delta * ONE
            if moved.told is not None:
                moved.told = moved.day
            if moved.told != moved.grd and not waits:
                moved.filed = (self._tick(), 0)
            if moved.told == moved.grd:
                moved.held = False
        stands: set[int] = set()  # the steps that stay untold
        for i, own in enumerate(owns):
            if own.told is None:
                previous = before[id(own)]
                stays = i < k or (
                    not (kind == "move" and i == k)
                    and own.why != "-"
                    and (not own.along or id(previous) in stands)
                )
                if stays:
                    stands.add(id(own))
                    continue
                if self._changes_nothing(meter, (own.direction, own.day)):
                    own.why, own.along = "-", False
                    continue
                own.told, own.why, own.along = own.day, "", False
            if own.told != own.grd and i >= k:
                own.filed = (own.filed[0], self._tick())
        self._tidy("-")
        for own in owns:  # announced where a stray already is: that one
            for m, stray in self.strays:
                if m == meter and own.told is not None and own.grd is None and stray == own.step:
                    own.grd = own.told
                    self.strays = [s for s in self.strays if s[1] is not stray]
                    break
        self._settle()

    def put_right(self, meter: int, k: int, delta: int, today: D) -> None:
        """The day of an entry in force, the meter in since: nobody is told."""
        own = self.meters[meter][k]
        (told,) = [t for t in self.told if t.of is own and t.direction == own.direction]
        effect = self.procedures[told.procedure].effect
        assert effect is not None
        if effect <= today and told.announced is None:
            told.announced = told.day  # its member was told then
        own.day += delta * ONE
        own.grd = own.told = told.day = own.day
        told.known = True

    def is_known(self, meter: int, i: int, today: D) -> bool:
        """Is step ``i`` where a meter already in entered, nothing planned
        since about its leaving? crm-backend then puts the day right and has nobody
        told (``isKnownEntry``)."""
        own, after = self.meters[meter][i], self.meters[meter][i + 1 :]
        if own.direction == "out" or own.day > today or own.grd != own.day:
            return False
        (told, *_more) = [t for t in self.told if t.of is own and t.direction == "in"][::-1]
        effect = self.procedures[told.procedure].effect
        begun = effect is not None and (told.known or effect <= own.day)
        return begun and all(o.told is None for o in after)

    # -- in letters -------------------------------------------------------------------------

    def letters(self, meter: int = 0) -> list[tuple[str, int]]:
        """Where each step stands, and in which procedure."""
        found: list[tuple[str, int]] = []
        for own in self.meters[meter]:
            if own.told is None:
                found.append((own.why, own.where if own.why not in "-e" else -1))
            elif own.told != own.grd:
                found.append(("X" if own.held else "D", self.draft or 0))
            else:
                last = [t for t in self.told if t.of is own and t.direction == own.direction][-1]
                signed = self.procedures[last.procedure].effect is not None
                found.append(("F" if signed else "S", last.procedure))
        return found


# -- the states ----------------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    """Where a meter stands before the correction, and the acts that lead there."""

    start: str  # direction of the first step
    where: str
    acts: tuple[Act, ...]

    @property
    def letters(self) -> str:
        return self.where.partition("~")[0].replace(".", "")

    def __str__(self) -> str:
        return f"{self.start}_{self.where}"


def timeline(start: str, n: int, axis: str = "ahead") -> list[Step]:
    """The steps of a shape, before the correction."""
    base = DAY + AXES[axis][0] * ONE
    return [(start if i % 2 == 0 else OTHER[start], base + GAP * i * ONE) for i in range(n)]


def filed(book: Book, steps: Sequence[Step]) -> int:
    """How many of these steps are filed."""
    days = {day for _direction, day in steps}
    return sum(own.day in days for own in book.meters[0])


@dataclass
class Game:
    """A book and the day it is: a shape played without the engine."""

    book: Book
    today: D
    first: int  # the place of the first step (after the entry of long ago)

    @property
    def steps(self) -> list[Own]:
        return self.book.meters[0][self.first :]

    @property
    def letters(self) -> list[tuple[str, int]]:
        return self.book.letters()[self.first :]

    def named(self, act: Act) -> Change:
        """The change of the first meter a manager acts on: a step's own, by
        its place (``defer``), or the nth attached (``defer_nth``)."""
        verb, n = act
        attached = [c for c in self.book.waiting(0) if not c.held]
        if str(verb).endswith("_nth"):
            return attached[int(n)]
        own = self.book.meters[0][self.first + n]
        (change,) = [c for c in attached if c.of is own and not c.back]
        return change

    def play(self, act: Act, steps: Sequence[Step] = ()) -> None:
        """One act. A step is named by its place in the timeline, a procedure
        by its number in the book."""
        verb, *rest = act
        book = self.book
        if verb == "file":
            book.file(*steps[filed(book, steps)])
        elif verb == "step":
            book.file(*next_step(book))
        elif verb in ("move", "delete"):
            i = self.first + rest[0]
            if verb == "move" and book.is_known(0, i, self.today):
                book.put_right(0, i, rest[1], self.today)
            else:
                book.correct(0, verb, i, rest[1])
        elif verb.startswith("defer"):
            book.defer(self.named(act))
        elif verb.startswith("exclude"):
            book.exclude(self.named(act))
        elif verb == "send":
            book.send()
        elif verb == "cancel":
            book.cancel()
        elif verb == "force":
            self.today = max(self.today, book.sign(rest[0], self.today))
        else:
            book.refuse(rest[0], "R" if verb == "refuse" else "L")

    def corrections(self) -> list[Act]:
        """What crm-backend accepts (``updateFutureMeterData``,
        ``deleteLatestMeterData``): a record that has started is not deleted,
        nor put off to a day to come. Moved, a step stays between its
        neighbours (``SHIFT`` < ``GAP``), as crm-backend wants it: all a move
        of another length would change is the side it falls on of today and of
        the days procedures take effect, which ``AXES`` vary, and whether it
        ends next to its neighbour, which no shape does (the day-by-day proof
        does, ``test_timeline_days.py``)."""
        found: list[Act] = []
        for k, own in enumerate(self.steps):
            started = own.day <= self.today
            for delta in (-SHIFT, SHIFT):
                if not (started and own.day + delta * ONE > self.today):
                    found.append(("move", k, delta))
            if not started:
                found.append(("delete", k, 0))
        return found

    def answers(self) -> list[Act]:
        """A refusal or a lapse, late."""
        found: list[Act] = []
        for n, procedure in enumerate(self.book.procedures):
            if procedure.state != "sent" or procedure.effect is not None:
                continue
            found.append(("lapse", n))
            if any(t.procedure == n and t.direction == "in" for t in self.book.told):
                found.append(("refuse", n))  # only an entry goes to the regulator
        return found


def next_step(book: Book) -> Step:
    """One more step, announced after the correction."""
    if not book.meters[0]:
        return ("in", DAY + 20 * ONE)  # before what the GRD may still have of it
    last = book.meters[0][-1]
    return (OTHER[last.direction], max(last.day, DAY) + 2 * GAP * ONE)


def opening(start: str, meters: int = 1) -> Game:
    """A meter that starts by leaving came in long ago, in force."""
    book = Book(meters=[[] for _ in range(meters)])
    if start == "out":
        book.file("in", INITIAL)
        book.send()
        book.sign(0, INITIAL)
    return Game(book, DAY, int(start == "out"))


def _possible(game: Game, steps: Sequence[Step], *, told_no: bool) -> Iterator[Act]:
    """What can happen next, before the correction."""
    book = game.book
    if filed(book, steps) < len(steps):
        yield ("file",)
    attached = [c for c in book.waiting() if not c.held]
    for i, own in enumerate(book.meters[0][game.first :]):
        if any(c.of is own for c in attached):
            yield ("defer", i)
            if told_no:
                yield ("exclude", i)
    if attached:
        yield ("send",)
    if book.draft is not None and told_no:
        yield ("cancel",)
    for n, procedure in enumerate(book.procedures):
        if procedure.state == "sent" and procedure.effect is None:
            yield ("force", n)
    if told_no:
        yield from game.answers()


def _reached(
    start: str, n: int, *, told_no: bool, same: Callable[[Game], Hashable]
) -> Iterator[tuple[Game, tuple[Act, ...]]]:
    """Every game of ``n`` steps the acts of the product lead to, by the
    shortest way. Of two that are the ``same``, the first one only, and what
    follows from it."""
    steps = timeline(start, n)
    seen = set()
    wave: list[tuple[Game, tuple[Act, ...]]] = [(opening(start), ())]
    while wave:
        following = []
        for game, acts in wave:
            key = same(game)
            if key in seen:
                continue
            seen.add(key)
            if len(game.steps) == n:
                yield game, acts
            for act in _possible(game, steps, told_no=told_no):
                after = copy.deepcopy(game)
                after.play(act, steps)
                following.append((after, (*acts, act)))
        wave = following


@functools.cache
def states(start: str, n: int, *, told_no: bool) -> list[State]:
    """Every state of ``n`` steps the product can bring about, told apart by
    their letters; ``told_no``: with refusals, exclusions and the like.

    Two games of the same letters are not always the same book: ``others`` has
    the rest, and no letters are reached from those alone (the matrix checks
    it)."""
    found = []
    names: Counter[str] = Counter()
    for game, acts in _reached(start, n, told_no=told_no, same=lambda g: _pattern(g.letters)):
        name = _named(game.letters)
        names[name] += 1
        found.append(State(start, name + (f"~{names[name]}" if names[name] > 1 else ""), acts))
    return found


@functools.cache
def others(start: str, n: int, *, told_no: bool) -> list[State]:
    """The states whose letters are those of one of ``states``, and whose book
    is another: the steps filed, sent or put down in another order. Two games
    of one book are one state for good: all that follows is read from it."""
    first = {}
    for state in states(start, n, told_no=told_no):
        game = opening(start)
        for act in state.acts:
            game.play(act, timeline(start, n))
        first[_pattern(game.letters)] = (state.where, _history(game))
    found = []
    names: Counter[str] = Counter()
    for game, acts in _reached(start, n, told_no=told_no, same=_history):
        where, history = first[_pattern(game.letters)]
        if _history(game) != history:
            names[where] += 1
            name = f"{where}{'' if '~' in where else '~'}b{names[where]}"
            found.append(State(start, name, acts))
    return found


def _history(game: Game) -> Hashable:
    """All the book says, but the numbers of the procedures and of the clock."""
    book = game.book
    numbers: dict[int, int] = {}

    def of(procedure: int) -> Hashable:
        if procedure < 0:
            return None
        its = book.procedures[procedure]
        return numbers.setdefault(procedure, len(numbers)), its.state, its.effect

    owns = book.meters[0]
    ranks = {at: i for i, at in enumerate(sorted({at for own in owns for at in own.filed}))}
    return (
        tuple(
            (
                *(own.step, own.grd, own.told, own.held, own.why, own.along, of(own.where)),
                *(ranks[at] for at in own.filed),
            )
            for own in owns
        ),
        tuple((t.direction, t.day, of(t.procedure), t.replaces, t.known) for t in book.told),
        tuple((g.direction, g.grd, g.held) for _meter, g in book.gone),
        (tuple(book.kept), tuple(book.strays), book.draft is None, game.today),
    )


def _pattern(letters: Sequence[tuple[str, int]]) -> tuple:
    numbers: dict[int, int] = {}
    return tuple((x, numbers.setdefault(p, len(numbers))) for x, p in letters)


def _named(letters: Sequence[tuple[str, int]]) -> str:
    name = ""
    for i, (x, procedure) in enumerate(letters):
        if i and letters[i - 1][0] == x and letters[i - 1][1] != procedure:
            name += "."
        name += x
    return name


# -- the shapes ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    """Everything before the correction."""

    state: State
    axis: str = "ahead"
    ready: bool = False  # the draft is ready
    stage: str = ""  # what is sent is at the "regulator", or "signed" and waiting
    meters: int = 1  # two: another meter follows the same steps, uncorrected

    def __str__(self) -> str:
        parts = [
            str(self.state),
            "ready" if self.ready else "",
            self.axis if self.axis != "ahead" else "",
            self.stage,
            "two" if self.meters == 2 else "",
        ]
        return "_".join(p for p in parts if p)

    def steps(self) -> list[Step]:
        return timeline(self.state.start, len(self.state.letters), self.axis)


@dataclass(frozen=True)
class Shape:
    setting: Setting
    correction: Act  # ("move", step, days) or ("delete", step, 0)
    then: tuple[Act, ...] = ()

    def __str__(self) -> str:
        return "_".join([str(self.setting), *(_word(a) for a in (self.correction, *self.then))])


def _word(act: Act) -> str:
    verb, *rest = act
    if verb == "move":
        return f"move{rest[0]}{'+' if rest[1] > 0 else '-'}"
    return ("del" if verb == "delete" else str(verb)) + (str(rest[0]) if rest else "")


def prepared(setting: Setting) -> Game:
    """The setting, without the engine."""
    game = opening(setting.state.start, setting.meters)
    steps = setting.steps()
    for act in setting.state.acts:
        game.play(act, steps)
    if setting.stage == "signed":
        for n, procedure in enumerate(game.book.procedures):
            if procedure.state == "sent" and procedure.effect is None:
                game.book.sign(n, game.today)
    if AXES[setting.axis][1]:
        letters = [x for x, _p in game.book.letters()[game.first :]]
        last = max(day for (_d, day), x in zip(steps, letters, strict=True) if x == "F")
        game.today = max(game.today, last) + ONE
    return game


def _then(setting: Setting, *acts: Act) -> Game:
    game = prepared(setting)
    for act in acts:
        game.play(act, setting.steps())
    return game


def _known(
    n: int, letters: str, *, some: str = "", among: Callable[..., list[State]] = states
) -> list[State]:
    """The states of ``n`` steps made of these letters (one of ``some``)."""
    told_no = bool(set(letters) & set("ERLCe-"))
    return [
        state
        for start in ("in", "out")
        for state in among(start, n, told_no=told_no)
        if set(state.letters) <= set(letters) and (not some or set(state.letters) & set(some))
    ]


def _corrected(setting: Setting) -> list[Shape]:
    return [Shape(setting, act) for act in prepared(setting).corrections()]


def core() -> Iterator[Shape]:
    for n in range(1, 5):
        for state in _known(n, "FSDX"):
            yield from _corrected(Setting(state))


def ready() -> Iterator[Shape]:
    for n in range(1, 4):
        for state in _known(n, "FSDX", some="DX"):
            yield from _corrected(Setting(state, ready=True))


def time() -> Iterator[Shape]:
    for axis in list(AXES)[1:]:
        for n in range(1, 4):
            for state in _known(n, "FSDX", some="F"):
                yield from _corrected(Setting(state, axis=axis))


def untold() -> Iterator[Shape]:
    for n in range(1, 4):
        for state in _known(n, "FSDXERLCe-", some="ERLCe"):
            yield from _corrected(Setting(state))


def order() -> Iterator[Shape]:
    """The same letters, come about otherwise."""
    for n in range(1, 4):
        for state in _known(n, "FSDXERLCe-", among=others):
            yield from _corrected(Setting(state))


def stage() -> Iterator[Shape]:
    for step in ("regulator", "signed"):
        for n in range(1, 4):
            for state in _known(n, "FSDX", some="S"):
                yield from _corrected(Setting(state, stage=step))


def action() -> Iterator[Shape]:
    """One manager's act on one change of the corrective draft."""
    for n in range(1, 4):
        for state in _known(n, "FSD"):
            for shape in _corrected(Setting(state)):
                book = _then(shape.setting, shape.correction).book
                for nth in range(sum(not c.held for c in book.waiting(0))):
                    for verb in ("defer_nth", "exclude_nth"):
                        yield replace(shape, then=((verb, nth),))


def late() -> Iterator[Shape]:
    """A refusal or a lapse after the correction: of what was sent before it,
    or of the corrective itself."""
    for n in range(1, 4):
        for state in _known(n, "FSD" if n == 3 else "FSDX", some="S"):
            for shape in _corrected(Setting(state)):
                for act in _then(shape.setting, shape.correction).answers():
                    yield replace(shape, then=(act,))
        for state in _known(n, "FSD"):
            for shape in _corrected(Setting(state)):
                yield from _corrective_refused(shape)


def _corrective_refused(shape: Shape) -> Iterator[Shape]:
    game = _then(shape.setting, shape.correction)
    n = game.book.draft
    if n is None or all(c.held for c in game.book.waiting()):
        return
    game.play(("send",))
    for act in game.answers():
        if act[1] == n:
            yield replace(shape, then=(("send",), act))


def later() -> Iterator[Shape]:
    """One more step filed after the correction: the deferrals hold."""
    for n in range(1, 4):
        for state in _known(n, "FSDX", some="X"):
            for shape in _corrected(Setting(state)):
                yield replace(shape, then=(("step",),))


def twice() -> Iterator[Shape]:
    """A second correction: at once, or once the corrective was sent, in
    force, refused, lapsed, cancelled or excluded."""
    for n in range(1, 3):
        for state in _known(n, "FSD"):
            for shape in _corrected(Setting(state)):
                game = _then(shape.setting, shape.correction)
                ways: list[tuple[Act, ...]] = [()]
                if (draft := game.book.draft) is not None:
                    ways += [(("send",),), (("send",), ("force", draft)), (("cancel",),)]
                    ways += [s.then for s in _corrective_refused(shape)]
                    ways += [(("exclude_nth", i),) for i in range(len(game.book.waiting(0)))]
                for way in ways:
                    then = _then(shape.setting, shape.correction, *way)
                    for act in then.corrections():
                        yield replace(shape, then=(*way, act))


def crossed() -> Iterator[Shape]:
    """Answers that cross the corrective, already sent: what it corrects is
    refused or lapses; or any of them is, once a second correction waits."""
    for n in range(1, 3):
        for state in _known(n, "FSD"):
            for shape in _corrected(Setting(state)):
                game = _then(shape.setting, shape.correction)
                corrective = game.book.draft
                if corrective is None:
                    continue
                game.play(("send",))
                for act in game.answers():
                    if act[1] != corrective:
                        yield replace(shape, then=(("send",), act))
                for again in game.corrections():
                    then = _then(shape.setting, shape.correction, ("send",), again)
                    for act in then.answers():
                        yield replace(shape, then=(("send",), again, act))
                    if then.book.draft is None:
                        continue
                    for verb in ("refuse", "lapse"):  # both sent, the first one refused
                        both = _then(shape.setting, shape.correction, ("send",), again, ("send",))
                        if (verb, corrective) in both.answers():
                            way = (("send",), again, ("send",), (verb, corrective))
                            yield replace(shape, then=way)


def two() -> Iterator[Shape]:
    """Two meters in the same procedures, one corrected."""
    for n in range(1, 3):
        for state in _known(n, "FSDX"):
            yield from _corrected(Setting(state, meters=2))


PARTS = {
    part.__name__: part
    for part in (
        *(core, ready, time, untold, order),
        *(stage, action, late, later, twice, crossed, two),
    )
}


def left_out() -> dict[str, int]:
    """What the parts do not play, in states, rule by rule. None is proven to
    add nothing. A part stops where one more step would cost hours: an act
    changes the step it is about and those that answer it, and shorter
    timelines have both; ``core`` alone goes to four. And the parts vary one
    thing at a time: a draft that is ready, a correction made late, an answer
    after it… are not combined, nor played on steps never told."""
    beyond = {
        "ready": (4, "FSDX", "DX"),
        "time": (4, "FSDX", "F"),
        "untold": (4, "FSDXERLCe-", "ERLCe"),
        "stage": (4, "FSDX", "S"),
        "action": (4, "FSD", ""),
        "late": (4, "FSDX", "S"),
        "later": (4, "FSDX", "X"),
        "twice": (3, "FSD", ""),
        "crossed": (3, "FSD", ""),
        "two": (3, "FSDX", ""),
    }
    found = {
        f"{part}: of {n} steps": len(_known(n, letters, some=some))
        for part, (n, letters, some) in beyond.items()
    }
    found["order: of 4 steps, all told"] = len(_known(4, "FSDX", among=others))
    deferred = [s for s in _known(3, "FSDX", some="S") if "X" in s.letters]
    found["late: of 3 steps, one deferred"] = len(deferred)
    return found


def refused() -> int:
    """The corrections of ``core``, ``time`` and ``untold`` that crm-backend
    refuses, and no shape plays: three a step otherwise."""
    settings = {shape.setting for part in (core, time, untold) for shape in part()}
    return sum(3 * len(s.state.letters) - len(prepared(s).corrections()) for s in settings)


#: Each showed a defect of its own: always run.
FOUND = frozenset(
    {
        "in_F_move0-_send_move0+_send_refuse1",
        "in_SF_del1_send_move0+_refuse2",
        "in_SS_move0+_send_move0+_send_lapse1",
        "in_SS_move0-_send_move0+_refuse0",
        "in_SS_move1-_send_move1+_refuse0",
        "in_SD_move1+_send_del1_send_lapse1",
        "in_S.S_del1_send_lapse1",
        "in_FS_move1+_send_move1-_lapse1",
        "in_S_move0+_send_move0-_refuse1",
        "out_S.S_del1_send_move0-_lapse3",
        "out_S_move0-_send_move0+_lapse1",
        "out_F_move0-_send_move0-_send_lapse2",
        "out_SS_move0+_send_move0+_refuse1",
        "out_SS_move0+_send_del1_refuse1",
        "out_SS_del0_send_refuse1",
        "out_S.S_move1+_send_move1-_lapse1",
        "out_DD_del1_send_del0_send_lapse1",
        "in_SS_move0-_move0-",
        "in_SS_move0+_move0+",
        "in_SD_move0+_cancel_move0-",
        "in_FD_move0-_send_refuse1_move0-",
        "in_SD_move0-_send_lapse1_move0+",
        "out_SD_move0+_cancel_move0-",
        "in_FDDS_del1",
        "in_FDS_ready_del0",
        "in_FDF_begun_move2-",
        "in_FDS_begun_move2+",
        "in_LEX_move0-",
        "in_LS_move0-",
        "in_RE_move0-",
        "in_RS_move0-",
        "in_LSC_del0",
        "in_RSR_del1",
        "in_DDF.F_del1",
        "in_SDSX_del1",
        "in_SDXS_del2",
        "in_SF_move0-_send_move0+",
        "in_SFD_move1+_refuse0",
        "in_S_move0-_lapse0",
        "in_SXF_move2+_step",
        "in_XXF_move1-_step",
        "in_XES_move2+",
        "in_FXS_del1_step",
        "in_DXS_del1_step",
        "in_XXS_del1_step",
        "out_DXS_del1_step",
        "out_DDS_del1",
        "out_F.FX_ready_del2",
        "out_FDS_del2_exclude_nth0",
        "out_FRE_move1-",
        "out_FXS_move1-_step",
        "out_SDF_move2+_defer_nth0",
        "out_S.S_move1+_send_force3_move1-",
        "out_SXS_move0+_step",
        "out_XEF_del2",
    }
)


#: One in so many shapes of each part by default, the same ones each time.
_STRIDE = {
    "core": 47,
    "time": 23,
    "untold": 53,
    "order": 53,
    "action": 41,
    "late": 37,
    "twice": 61,
    "crossed": 31,
    "two": 7,
}
_CHUNK = 12  # shapes a test plays from one setting


def only_named() -> Callable[[str], bool] | None:
    """``MATRIX_ONLY``: a text the names contain, or a log of an earlier run,
    whose shapes that did not pass are played again."""
    only = os.environ.get("MATRIX_ONLY")
    if not only:
        return None
    if not os.path.isfile(only):
        return lambda name: only in name
    with open(only, encoding="utf-8") as log:
        lines = [line.rstrip("\n").split("\t") for line in log]
    failed = {name for name, *faults in lines if faults != ["ok"]}
    return lambda name: name in failed


def sample() -> list[tuple[Setting, list[Shape]]]:
    """What the matrix runs, by setting: every shape with ``MATRIX=full``,
    otherwise those of one step and every so many of the others."""
    full, only = os.environ.get("MATRIX") == "full", only_named()
    groups: dict[str, list[Shape]] = {}
    for name, part in PARTS.items():
        stride = 1 if full or only else _STRIDE.get(name, 29)
        for i, shape in enumerate(part()):
            if only and not only(str(shape)):
                continue
            if i % stride == 0 or str(shape) in FOUND:
                groups.setdefault(f"{name}-{shape.setting}", []).append(shape)
    if only and not groups:
        raise ValueError(f"MATRIX_ONLY={os.environ['MATRIX_ONLY']}: no shape of that name")
    return [
        (shapes[0].setting, shapes[at : at + _CHUNK])
        for shapes in groups.values()
        for at in range(0, len(shapes), _CHUNK)
    ]


def intervals(days: Sequence[tuple[D, bool]]) -> list[tuple[D, D | None]]:
    """[(first day, last day)] from the days where being in may change."""
    out: list[tuple[D, D | None]] = []
    start: D | None = None
    for day, there in days:
        if there and start is None:
            start = day
        elif not there and start is not None:
            out.append((start, day - ONE))
            start = None
    if start is not None:
        out.append((start, None))
    return out
