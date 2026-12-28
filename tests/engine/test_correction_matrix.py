"""Every correction crm-backend can send about one meter, checked against
oracles that know nothing of the engine.

``correction_space.py`` says which shapes there are and keeps, for each, the
book of what the GRD is told. Here the same acts are brought about by the
product's own paths: the events filed as the worker files them, a manager's
deferral, exclusion, sending or cancelling through ``ProcedureService``, every
status of the route answered in turn, the core told after each (its EXCLUDE
and its alignment trigger are the real ones), and the real daily job on every
day something happens. The CRM's own record of the meter (``meter_data``)
follows what a person says of it.

Oracles:

1. **the book**, after EVERY act: what was sent and what the draft holds,
   attached or deferred, are the book's, change by change: no step missing,
   none twice, no pair that cancels itself in a draft, no deferral lost or
   gained;
2. **rows**: the GRD has the meter from max(effect date, own day) of each step
   (``there``: what the book says was in force by that day, steps and
   take-backs cancelling each other; the effect date is the space's own
   computation). On each day of the job, and the day before the next, the badge
   as the CRM reads it (``latestBySubject``) says in exactly then, and points
   at the procedure of the entry or of the exit; no two rows of the meter share
   a day in; no row waits that no step to come explains; at the end the rows
   show the same days, stay by stay, and none waits;
3. **told**: one "meter active" per entry, on the day it brings the meter in,
   also when it is the take-back of an exit that restores it, its own day
   having told nobody;
4. **record**: the CRM's record of the meter is active on the days the GRD
   has it, waits on the others, and is split nowhere else.

What no shape varies: a correction whose events are mixed with another
operation's, or with other changes of the operation (keys, a representative); a
meter the baseline knew, or a known entry; steps on days that follow one
another, a stay of one day (the day-by-day proof has them); more than four
steps, more than two corrections; a crm-backend that does not say which event is
the last (``test_told_once.py``); the day of the first event, always 2 November
2026; days the daily job missed (day-by-day proof); a crash, an event that comes
back (``test_core_events_worker.py``); a refused change filed again by hand
(``test_refiling.py``). What the space itself leaves out is counted:
``test_what_the_space_leaves_out``.

``MATRIX=full`` runs every shape; by default a fixed sample does.
``MATRIX_LOG=<file>`` gets one line per shape run (its faults, or "ok"),
``MATRIX_ONLY=<text>`` keeps the shapes whose name contains it,
``MATRIX_TRACE=1`` with ``-s`` prints the rows at each act, ``MATRIX_DEBUG=1``
the changes.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select, text

from api.admin.procedures import ProcedureService
from engine import effects
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import DossierModel
from tests.crm_reads import rank
from tests.engine import correction_space as space
from tests.engine.correction_space import DAY, INITIAL, ONE, Act, D, Game, Setting, Shape, Step
from tests.engine.test_corrections import _job, _member_with_a_user
from tests.engine.test_effects import _answer
from tests.engine.test_moves import _morning, _step
from tests.engine.world import EAN, NOW, World, dossier, event, make_world, route
from tests.notifications import notifications_of

TAKEN_BACK = "configuration_deleted"

# -- the CRM side: membershipCorrection, mirrored ------------------------------------


@dataclass(frozen=True)
class Crossing:
    """From ``date`` on, the meter is in ``after`` instead of ``before``."""

    date: D
    before: int | None
    after: int | None


@dataclass(frozen=True)
class Announced:
    operation: int
    direction: str  # "in" or "out"
    date: D


@dataclass(frozen=True)
class Event:
    kind: str  # "added" or "removed"
    operation: int
    date: D
    reason: str
    last: bool = False


def steps_of(crossings: Sequence[Crossing]) -> list[Announced]:
    out: list[Announced] = []
    for crossing in crossings:
        if crossing.before == crossing.after:
            continue
        if crossing.before is not None:
            out.append(Announced(crossing.before, "out", crossing.date))
        if crossing.after is not None:
            out.append(Announced(crossing.after, "in", crossing.date))
    return out


def _unchanged(step: Announced, steps: list[Announced], others: list[Announced]) -> bool:
    own = [s for s in steps if s.operation == step.operation]
    other = [s for s in others if s.operation == step.operation]
    upto = own[: own.index(step) + 1]
    return all(
        len(other) > i and other[i].direction == s.direction and other[i].date == s.date
        for i, s in enumerate(upto)
    )


def correction_events(
    announced: Sequence[Crossing], current: Sequence[Crossing], *, deleted: bool
) -> list[Event]:
    """In crm-backend's order: every changed step taken back, latest first,
    then announced again in order; the last of each operation says so."""
    was, now = steps_of(announced), steps_of(current)
    taken = [s for s in was if not _unchanged(s, was, now)]
    again = [s for s in now if not _unchanged(s, now, was)]
    back_reason = TAKEN_BACK
    on_reason = TAKEN_BACK if deleted else "configuration"
    events = [
        Event("added" if s.direction == "out" else "removed", s.operation, s.date, back_reason)
        for s in reversed(taken)
    ] + [
        Event("added" if s.direction == "in" else "removed", s.operation, s.date, on_reason)
        for s in again
    ]
    last = {e.operation: i for i, e in enumerate(events)}
    return [replace(e, last=last[e.operation] == i) for i, e in enumerate(events)]


def _read(events: list[Event]) -> list[str]:
    """``*``: the last of its operation."""
    return [f"{e.kind} {e.operation} {e.date.isoformat()}{'*' if e.last else ''}" for e in events]


class TestTheGeneratorAgreesWithCrmBackend:
    """The sequences crm-backend's tests pin
    (``tests/units/meter/meter-correction-id.test.ts``)."""

    D_PAST, D30, D45, D60, D3 = (
        D(2026, 1, 1),
        D(2027, 3, 1),
        D(2027, 3, 16),
        D(2027, 4, 1),
        D(2027, 5, 1),
    )

    def test_an_entry_moved(self):
        was = [Crossing(self.D30, None, 2)]
        now = [Crossing(self.D45, None, 2)]
        assert _read(correction_events(was, now, deleted=False)) == [
            "removed 2 2027-03-01",
            "added 2 2027-03-16*",
        ]

    def test_an_exit_moved(self):
        was = [Crossing(self.D30, 1, None)]
        now = [Crossing(self.D45, 1, None)]
        assert _read(correction_events(was, now, deleted=False)) == [
            "added 1 2027-03-01",
            "removed 1 2027-03-16*",
        ]

    def test_a_move_between_two_operations(self):
        was = [Crossing(self.D30, 1, 2)]
        now = [Crossing(self.D45, 1, 2)]
        assert _read(correction_events(was, now, deleted=False)) == [
            "removed 2 2027-03-01",
            "added 1 2027-03-01",
            "removed 1 2027-03-16*",
            "added 2 2027-03-16*",
        ]

    def test_a_deletion_between_two_operations(self):
        was = [Crossing(self.D30, 1, 2), Crossing(self.D60, 2, None)]
        now = [Crossing(self.D60, 1, None)]
        assert _read(correction_events(was, now, deleted=True)) == [
            "added 2 2027-04-01",
            "removed 2 2027-03-01*",
            "added 1 2027-03-01",
            "removed 1 2027-04-01*",
        ]

    def test_an_edit_takes_back_every_later_step(self):
        was = [Crossing(self.D30, None, 2), Crossing(self.D60, 2, None), Crossing(self.D3, None, 2)]
        now = [Crossing(self.D45, None, 2), Crossing(self.D60, 2, None), Crossing(self.D3, None, 2)]
        assert _read(correction_events(was, now, deleted=False)) == [
            "removed 2 2027-05-01",
            "added 2 2027-04-01",
            "removed 2 2027-03-01",
            "added 2 2027-03-16",
            "removed 2 2027-04-01",
            "added 2 2027-05-01*",
        ]

    def test_an_operation_whose_steps_did_not_change_is_left_silent(self):
        was = [Crossing(self.D30, 1, 2), Crossing(self.D60, 2, None), Crossing(self.D3, None, 3)]
        now = [Crossing(self.D45, 1, 2), Crossing(self.D60, 2, None), Crossing(self.D3, None, 3)]
        assert _read(correction_events(was, now, deleted=False)) == [
            "added 2 2027-04-01",
            "removed 2 2027-03-01",
            "added 1 2027-03-01",
            "removed 1 2027-03-16*",
            "added 2 2027-03-16",
            "removed 2 2027-04-01*",
        ]

    def test_a_deletion_joins_its_neighbours(self):
        was = [Crossing(self.D30, 1, 2), Crossing(self.D60, 2, None), Crossing(self.D3, None, 2)]
        now = [Crossing(self.D60, 1, None), Crossing(self.D3, None, 2)]
        assert _read(correction_events(was, now, deleted=True)) == [
            "removed 2 2027-05-01",
            "added 2 2027-04-01",
            "removed 2 2027-03-01",
            "added 1 2027-03-01",
            "removed 1 2027-04-01*",
            "added 2 2027-05-01*",
        ]


# -- the engine side ---------------------------------------------------------------


@dataclass
class Row:
    id: int
    meter: int
    origin: int
    status: int
    start: D | None
    end: D | None
    ref: str | None

    def covers(self, day: D) -> bool:
        begun = self.start is not None and self.start <= day
        return begun and (self.end is None or day <= self.end)


@dataclass
class Applied:
    """One change in force: what the GRD was told, and since when it holds."""

    entering: bool
    day: D
    effect: D  # the day it changes something
    since: D  # in force since
    procedure: int
    announced: D  # the day a member hears of it


class Ledger:
    """Where the GRD has the meter. On a day, a step counts once its procedure
    is in force; a step and its take-back cancel each other from the day both
    are, and the take-back of a step it refused says nothing; the last of what
    is left, by its own day, says where the meter is."""

    def __init__(self, book: space.Book, meter: int) -> None:
        self.changes = []
        for told in book.told:
            effect = book.procedures[told.procedure].effect
            if told.meter != meter or effect is None:
                continue
            if told.takes is not None and told.takes not in book.told:
                continue  # it takes back a step the GRD refused
            since = told.day if told.known else effect
            begins = max(since, told.day)
            self.changes.append(
                Applied(
                    told.direction == "in",
                    told.day,
                    begins,
                    since,
                    told.procedure,
                    told.announced or begins,
                )
            )

    def last(self, day: D) -> Applied | None:
        """The change behind where the meter is on ``day``."""
        applied = [c for c in self.changes if c.since <= day and c.day <= day]
        net: Counter[D] = Counter()
        for change in applied:
            net[change.day] += 1 if change.entering else -1
        for on in sorted(net, reverse=True):
            if net[on]:
                return [c for c in applied if c.day == on and c.entering == (net[on] > 0)][-1]
        return None

    def there(self, day: D) -> bool:
        last = self.last(day)
        return last is not None and last.entering

    def days(self) -> list[D]:
        """Every day something changes."""
        return sorted({c.effect for c in self.changes})

    def stays(self) -> list[tuple[D, D | None]]:
        return space.intervals([(day, self.there(day)) for day in self.days()])


class _Service(ProcedureService):
    """The product's use cases on a day of the test, without their answer."""

    today: D = DAY

    def _now(self) -> datetime.datetime:  # type: ignore[override]
        return _morning(self.today)

    async def procedure(self, id_community: int, dossier_id: int) -> dict:
        return {}


class DivergedError(AssertionError):
    """The engine and the book no longer say the same: nothing after counts."""


@dataclass
class Run:
    """One shape, played in the engine and in the book."""

    world: World
    members: list[int]
    game: Game
    setting: Setting
    today: D = DAY
    faults: list[str] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    dossiers: dict[int, int] = field(default_factory=dict)  # by number in the book
    edited: D = datetime.date.min  # when a person last changed the CRM's record
    own: frozenset[D] = frozenset()  # every day the CRM ever gave a step
    #: The days the record then waited, by meter: [(first, last)].
    waited: dict[int, list[tuple[D, D | None]]] = field(default_factory=dict)
    corrections: int = 0

    @property
    def book(self) -> space.Book:
        return self.game.book

    @property
    def meters(self) -> range:
        return range(self.setting.meters)

    @property
    def service(self) -> _Service:
        service = _Service(
            local_session=self.world.session,
            crm_session=self.world.session,
            crm_read=SqlEngineCrmRead(self.world.session),
            effects=SqlCoreEffects(self.world.session),
            registry=self.world.registry,
            region_of=lambda _code: 1,
        )
        service.today = self.today
        return service

    def fault(self, what: str) -> None:
        self.faults.append(f"{self.today}: {what}")

    # -- reading ----------------------------------------------------------------

    async def changes(self) -> list[Any]:
        """The meters' changes a procedure carries, with where each is: "draft"
        or "grd" (sent or in force)."""
        found = await self.world.session.execute(
            text(
                "SELECT c.id, c.kind, c.subject_ref, c.status, c.payload_json, "
                " d.id AS procedure, d.status AS procedure_status "
                "FROM change c JOIN dossier d ON d.id = c.id_dossier "
                "WHERE c.id_community = :c AND c.kind IN ('meter_added', 'meter_removed') "
                "ORDER BY c.id"
            ),
            {"c": self.world.id_community},
        )
        return list(found)

    async def compare(self, label: str) -> None:
        """1. The engine's changes and the book's, one by one."""
        rows = await self.changes()
        if os.environ.get("MATRIX_DEBUG"):
            print(f"-- {self.today} {label}")
            for row in rows:
                print(f"  #{row.id} {_shown(row)}")
        got: Counter[tuple] = Counter()
        for row in rows:
            attached = row.status == int(ChangeStatus.ATTACHED)
            is_open = row.procedure_status in (ProcedureStatus.DRAFT, ProcedureStatus.READY)
            if row.status == int(ChangeStatus.APPLIED) or (
                attached and row.procedure_status == int(ProcedureStatus.SENT)
            ):
                where = "grd"
            elif is_open and (attached or row.status == int(ChangeStatus.DEFERRED)):
                where = "draft" if attached else "deferred"
            else:
                continue
            got[(EAN.index(row.subject_ref), *_step_of(row), where, row.procedure)] += 1
        draft = await self.draft()
        if (draft is None) != (self.book.draft is None):
            raise DivergedError(f"{label}: draft {draft and draft.id}, the book {self.book.draft}")
        if draft is not None and self.book.draft is not None:
            self.dossiers.setdefault(self.book.draft, draft.id)
        wanted = Counter(
            (t.meter, t.direction, t.day, "grd", self.dossiers[t.procedure]) for t in self.book.told
        )
        wanted += Counter(
            (
                c.meter,
                c.direction,
                c.day,
                "deferred" if c.held else "draft",
                self.dossiers[self.book.draft],  # type: ignore[index]
            )
            for c in self.book.waiting()
        )
        if got != wanted:
            raise DivergedError(
                f"{label}: holds {_listed(got - wanted)} instead of {_listed(wanted - got)}"
            )

    async def read_rows(self, label: str) -> None:
        found = await self.world.session.execute(
            text(
                "SELECT id, subject_ref, id_dossier_origin, regulatory_status, valid_from, "
                " valid_to, regulatory_ref FROM regulatory_link_status "
                "WHERE id_community = :c AND subject_type = 1 ORDER BY id"
            ),
            {"c": self.world.id_community},
        )
        self.rows = [Row(r[0], EAN.index(r[1]), *r[2:]) for r in found]
        if os.environ.get("MATRIX_TRACE"):
            shown = "  ".join(
                f"{'ab'[r.meter]}P{r.origin}:{r.status} {r.start or '-'}..{r.end or '-'}"
                for r in self.rows
            )
            print(f"{self.today} {label:<18} {shown}")

    async def records(self, meter: int) -> list[tuple[int, int, D, D | None]]:
        found = await self.world.session.execute(
            text(
                "SELECT id, status, start_date, end_date FROM meter_data "
                "WHERE id_community = :c AND ean = :ref ORDER BY start_date"
            ),
            {"c": self.world.id_community, "ref": EAN[meter]},
        )
        return [tuple(r) for r in found]

    async def draft(self) -> DossierModel | None:
        row = await self.world.session.scalar(
            select(DossierModel).where(
                DossierModel.id_community == self.world.id_community,
                DossierModel.family == "FAKE_CHANGE",
                DossierModel.status.in_((int(ProcedureStatus.DRAFT), int(ProcedureStatus.READY))),
            )
        )
        if row is not None:
            await self.world.session.refresh(row)
        return row

    async def _change(self, change: space.Change) -> int:
        """The engine's change behind one of the draft."""
        (found,) = [
            row.id
            for row in await self.changes()
            if row.status == int(ChangeStatus.ATTACHED)
            and row.procedure == self.dossiers[self.book.draft]  # type: ignore[index]
            and row.subject_ref == EAN[change.meter]
            and _step_of(row) == (change.direction, change.day)
        ]
        return int(found)

    # -- acting -----------------------------------------------------------------

    async def play(self, act: Act, steps: Sequence[Step] = ()) -> None:
        """One act, in the engine then in the book, and the two compared."""
        verb, *rest = act
        book, community = self.book, self.world.id_community
        if verb in ("file", "step"):
            step = steps[space.filed(book, steps)] if verb == "file" else space.next_step(book)
            self.game.play(act, steps)
            for meter in self.meters:
                await self.record(meter)
                await self.announce(meter, step, reason="configuration")
        elif verb in ("move", "delete"):
            await self.correct(act)
        elif verb == "send":
            draft = await self.draft()
            assert draft is not None
            await self.send(draft)
            self.game.play(act)
        elif verb == "cancel":
            draft = await self.draft()
            assert draft is not None
            draft_id = draft.id
            await self.service.transition(
                community,
                draft_id,
                to_step="cancelled",
                reason="by hand",
                on=self.today,
                actor="manager",
            )
            await self.told_the_core(draft_id, "cancelled")
            self.game.play(act)
        elif verb in ("defer", "exclude", "defer_nth", "exclude_nth"):
            change = self.game.named(act)
            change_id, draft_id = await self._change(change), self.dossiers[book.draft or 0]
            if verb.startswith("defer"):
                await self.service.defer_change(community, draft_id, change_id, actor="manager")
            else:
                await self.service.exclude_change(
                    community, draft_id, change_id, reason="by hand", actor="manager"
                )
            await self.told_the_core(draft_id, verb)
            self.game.play(act)
        elif verb == "force":
            await self.advance(await self.sign(rest[0]))
            self.game.today = max(self.game.today, self.today)
        else:
            await self.told_no(verb, rest[0])
            self.game.play(act)
        await self.compare("_".join(str(a) for a in act))
        self.waiting()

    async def announce(self, meter: int, step: Step, *, reason: str, **more: Any) -> None:
        """One event of the core, filed, and the core told when it says so."""
        direction, day = step
        result = await route(
            self.world,
            event(
                self.world,
                "operation.meter_added" if direction == "in" else "operation.meter_removed",
                payload={
                    "ean": EAN[meter],
                    "effective_date": day.isoformat(),
                    "id_member": self.members[meter],
                    "grd": "ORES",
                    "injection_status": None,
                    "status": 1,
                    "id_sharing_operation": self.world.operation,
                    "reason": reason,
                    **more,
                },
            ),
        )
        if result.to_sync:
            await self.sync(f"{direction} {day}", *result.to_sync)

    async def sync(self, label: str, *ids: int) -> None:
        """As the worker and the API do after each commit."""
        taken = await effects.sync(
            self.world.session,
            self.world.session,
            SqlEngineCrmRead(self.world.session),
            SqlCoreEffects(self.world.session),
            self.world.registry,
            self.world.id_community,
            ids,
            now=_morning(self.today),
        )
        if not taken:
            self.fault(f"refused by the core, {label}")
        await self.check(label)

    async def correct(self, act: Act) -> None:
        """A person changes the first meter's record; crm-backend says so."""
        verb, k, delta = act
        i = self.game.first + k
        own = self.book.meters[0][i]
        before = _timeline(self.book)
        known = verb == "move" and await self.is_known_entry(0, own.day)
        if known != (verb == "move" and self.book.is_known(0, i, self.game.today)):
            raise DivergedError(f"crm-backend says known={known}, the book does not")
        was = own.day
        self.game.play(act)
        await self.record(0)
        self.corrections += 1
        correction = f"c-{self.corrections}"
        if known:
            await self.announce(
                0,
                ("in", own.day),
                reason="configuration",
                correction_id=correction,
                correction_last=True,
                already_authorised=True,
                previous_effective_date=was.isoformat(),
            )
            return
        for e in correction_events(
            _crossings(before), _crossings(_timeline(self.book)), deleted=verb == "delete"
        ):
            await self.announce(
                0,
                ("in" if e.kind == "added" else "out", e.date),
                reason=e.reason,
                correction_id=correction,
                correction_last=e.last,
            )

    async def is_known_entry(self, meter: int, day: D) -> bool:
        """crm-backend's ``isKnownEntry``, for the record starting on ``day``."""
        records = await self.records(meter)
        at = next((n for n, r in enumerate(records) if r[2] == day), None)
        if at is None or day > self.today or records[at][1] != 1:
            return False
        if at and records[at - 1][3] == day - ONE:  # the record before is in the operation too
            return False
        row = _read_by_the_crm([r for r in self.rows if r.meter == meter], day)
        return row is None or row.status == int(RegulatoryStatus.ACTIVE)

    async def send(self, procedure: DossierModel) -> None:
        """« Marquer comme envoyée »: the deferred changes go to the next draft."""
        procedure_id = procedure.id
        if procedure.step == "draft":
            await _step(self.world, procedure, "ready")
        await self.service.send(
            self.world.id_community,
            procedure_id,
            on=self.today,
            channel=None,
            subject=None,
            body_text=None,
            file=None,
            actor="manager",
        )
        await self.told_the_core(procedure_id, "sent")

    async def told_the_core(self, procedure_id: int, label: str) -> None:
        """The use case synced after its commit: did the core take it?"""
        procedure = await dossier(self.world, procedure_id)
        if (procedure.effect_error_json or {}).get("kind"):
            self.fault(f"refused by the core, P{procedure_id} {label}")
        await self.check(f"P{procedure_id} {label}")

    async def answer(self, number: int, *codes: str) -> None:
        """Each answer recorded on its own, the core told after each."""
        for code in codes:
            procedure = await dossier(self.world, self.dossiers[number])
            await _answer(self.world, procedure, code, day=self.today)
            await self.sync(f"P{procedure.id} {code}", procedure.id)

    async def told_no(self, verb: str, number: int) -> None:
        if verb == "refuse":
            procedure = await dossier(self.world, self.dossiers[number])
            assert procedure.variant == "full"
            if procedure.step == "sent":
                await self.answer(number, "review_ack")
            await self.answer(number, "refusal")
        else:
            await self.answer(number, "missing_info_notice")
            procedure = await dossier(self.world, self.dossiers[number])
            await _step(self.world, procedure, "lapsed")
            await self.sync("lapsed", procedure.id)

    async def sign(self, number: int) -> D:
        """From sent to signed, each status in turn. The effect date."""
        procedure = await dossier(self.world, self.dossiers[number])
        if procedure.variant == "full" and procedure.step == "sent":
            await self.answer(number, "review_ack")
        await self.answer(number, "approval", "signed_return")
        effect = self.book.sign(number, self.today)
        procedure = await dossier(self.world, self.dossiers[number])
        assert procedure.effective_date == effect
        return effect

    async def job(self, day: D) -> None:
        """The daily job. The rows of the last run held until the day before."""
        if self.today < day:
            self.badge(day - ONE)
        self.today = day
        report = await _job(self.world, day)
        if report.effects_blocked or report.failed:
            self.fault("the core refused an in-force write")
        await self.check("job")
        self.badge(day)

    async def advance(self, to: D) -> None:
        """The daily job until ``to``, on the days something happens."""
        days = {day for m in self.meters for day in Ledger(self.book, m).days()}
        days |= {own.day for owns in self.book.meters for own in owns}
        days |= {p.effect for p in self.book.procedures if p.effect is not None}
        for day in sorted(d for d in days if self.today < d < to):
            await self.job(day)
        await self.job(to)

    # -- the oracles of every act ---------------------------------------------------

    def badge(self, day: D) -> None:
        """2. The CRM's reading of the rows, against the GRD's."""
        for meter in self.meters:
            ledger = Ledger(self.book, meter)
            row = _read_by_the_crm([r for r in self.rows if r.meter == meter], day)
            shown = (
                row is not None
                and row.status in (int(RegulatoryStatus.ACTIVE), int(RegulatoryStatus.LEAVING))
                and row.covers(day)
            )
            if shown != ledger.there(day):
                self.faults.append(f"{day}: badge {'in' if shown else 'out'}, {row}")
            elif shown and row is not None:
                entries = {
                    str(self.dossiers[c.procedure])
                    for c in ledger.changes
                    if c.entering and c.effect == row.start
                }
                exits = {
                    str(self.dossiers[c.procedure])
                    for c in [*self.book.told, *_in_the_draft(self.book)]
                    if c.meter == meter and c.direction == "out"
                }
                leaving = row.status == int(RegulatoryStatus.LEAVING)
                if row.ref not in (entries | exits if leaving else entries):
                    self.faults.append(
                        f"{day}: in from {row.start} by {entries}, the row says {row}"
                    )

    async def check(self, label: str) -> None:
        await self.read_rows(label)
        for meter in self.meters:
            rows = [r for r in self.rows if r.meter == meter]
            held = sorted(
                (r.start, r.end or datetime.date.max)
                for r in rows
                if r.status in (5, 6, 7) and r.start is not None
            )
            for (_start, end), (start, _end) in pairwise(held):
                if start <= end:
                    self.fault(f"two rows on {start}, {label}: {rows}")

    def waiting(self) -> None:
        """The rows still to notify, pending or authorised that no entry still
        to come explains. A lapsed entry is to notify again."""
        for row in self.rows:
            if row.status > int(RegulatoryStatus.AUTHORIZED):
                continue
            to_come = {
                str(self.dossiers[t.procedure])
                for t in self.book.told
                if t.meter == row.meter
                and t.direction == "in"
                and (
                    (effect := self.book.procedures[t.procedure].effect) is None
                    or max(effect, t.day) > self.today
                )
            } | {
                str(self.dossiers[c.procedure])
                for c in _in_the_draft(self.book)
                if c.meter == row.meter and c.direction == "in"
            }
            lapsed = {
                str(self.dossiers[n])
                for n, p in enumerate(self.book.procedures)
                if p.state == "lapsed"
            }
            if row.ref not in (to_come | lapsed if row.status == 1 else to_come):
                self.fault(f"a row waits for nothing: {row}")

    # -- the CRM's record of the meter ------------------------------------------------

    async def record(self, meter: int) -> None:
        """What a person says of the meter, in ``meter_data``: a new stay is a
        waiting record; one whose days change keeps its status and where it was
        split; between two records of one stay, the first runs on."""
        session, community = self.world.session, self.world.id_community
        was = await self.records(meter)
        await session.execute(
            text("DELETE FROM meter_data WHERE id_community = :c AND ean = :ref"),
            {"c": community, "ref": EAN[meter]},
        )
        days = [(own.day, own.direction == "in") for own in self.book.meters[meter]]
        latest = datetime.date.max
        for start, end in space.intervals(days):
            kept = [
                (status, max(first, start))
                for _id, status, first, last in was
                if first <= (end or latest) and (last is None or last >= start)
            ] or [(3, start)]
            starts = [start, *(first for _status, first in kept[1:])]
            ends = [*(first - ONE for first in starts[1:]), end]
            for (status, _first), first, last in zip(kept, starts, ends, strict=True):
                await session.execute(
                    text(
                        "INSERT INTO meter_data (ean, id_member, id_sharing_operation, status, "
                        " client_type, grd, start_date, end_date, id_community) "
                        "VALUES (:ean, :member, :op, :status, 1, 'ORES', :start, :end, :c)"
                    ),
                    {
                        "ean": EAN[meter],
                        "member": self.members[meter],
                        "op": self.world.operation,
                        "status": status,
                        "start": first,
                        "end": last,
                        "c": community,
                    },
                )
        self.edited = self.today
        self.own |= {own.day for own in self.book.meters[meter]}
        self.waited[meter] = [
            (first, last) for _i, status, first, last in await self.records(meter) if status == 3
        ]


def _step_of(row: Any) -> Step:
    payload = _payload(row)
    day = D.fromisoformat(str(payload["effective_date"])[:10])
    return ("in" if row.kind == "meter_added" else "out", day)


def _payload(row: Any) -> dict[str, Any]:
    raw = row.payload_json
    return dict(json.loads(raw) if isinstance(raw, str) else raw)


def _shown(row: Any) -> str:
    marks = {k: v for k, v in _payload(row).items() if k in _MARKS}
    return (
        f"{row.subject_ref[-2:]} {' '.join(map(str, _step_of(row)))} st={row.status} "
        f"P{row.procedure}:{row.procedure_status} {marks}"
    )


_MARKS = (
    "announced_again",
    "announced_for",
    "corrects",
    "deferral_carried",
    "deferred",
    "effect_day",
    "episode",
    "excluded",
    "late_effect",
    "left_the_crm",
    "taken_back",
    "takes_back",
    "told_active",
)


def _listed(steps: Counter[tuple]) -> list[str]:
    return [
        f"{'ab'[m]} {direction} {day} {where} P{p}" + (f" x{n}" if n > 1 else "")
        for (m, direction, day, where, p), n in sorted(steps.items(), key=str)
    ]


def _in_the_draft(book: space.Book) -> list[space.Told]:
    return [space.Told(c.meter, c.direction, c.day, book.draft or 0) for c in book.waiting()]


def _read_by_the_crm(rows: Sequence[Row], day: D) -> Row | None:
    """``latestBySubject``."""
    order = sorted(rows, key=lambda r: (rank(r.status, r.start, r.end, day), -r.id))
    return order[0] if order else None


def _timeline(book: space.Book) -> list[Step]:
    return [own.step for own in book.meters[0]]


def _crossings(steps: Sequence[Step]) -> list[Crossing]:
    return [
        Crossing(day, None, 1) if direction == "in" else Crossing(day, 1, None)
        for direction, day in steps
    ]


# -- a shape, brought about ------------------------------------------------------------------


async def realise(db_session, setting: Setting) -> Run:
    """The meters before the correction."""
    world = await make_world(db_session)
    members = [await _member_with_a_user(world, f"m{n}") for n in range(setting.meters)]
    start = setting.state.start
    nothing_yet = Game(space.Book(meters=[[] for _ in members]), DAY, int(start == "out"))
    run = Run(world, members, nothing_yet, setting)
    # The module is on before the meter is known: no baseline speaks of it.
    await route(world, event(world, "operation.renamed"))
    for meter in run.meters:
        await world.session.execute(
            text("INSERT INTO meter (ean, id_community) VALUES (:ean, :c)"),
            {"ean": EAN[meter], "c": world.id_community},
        )
    if start == "out":
        run.today = run.game.today = INITIAL
        for act in (("file",), ("send",), ("force", 0)):
            await run.play(act, [("in", INITIAL)])
        run.today = run.game.today = DAY
    steps = setting.steps()
    for act in setting.state.acts:
        await run.play(act, steps)
    letters = [x for x, _p in run.book.letters()[run.game.first :]]
    assert "".join(letters) == setting.state.letters
    draft = await run.draft()
    if setting.ready and draft is not None and draft.step == "draft":
        await _step(world, draft, "ready")
    for n, procedure in enumerate(run.book.procedures):
        if setting.stage and procedure.state == "sent" and procedure.effect is None:
            if setting.stage == "signed":
                await run.sign(n)
            elif (await dossier(world, run.dossiers[n])).variant == "full":
                await run.answer(n, "review_ack")
    if space.AXES[setting.axis][1]:  # what is in force took effect
        last = max(day for (_d, day), x in zip(steps, letters, strict=True) if x == "F")
        await run.advance(max(run.today, last) + ONE)
        run.game.today = run.today
    prepared = space.prepared(setting)
    assert (run.today, run.game.today) == (prepared.today, prepared.today)
    return run


async def finish(run: Run) -> None:
    """Every draft sent (one that only holds deferred changes is cancelled:
    either way they go to the next), every procedure answered, signed and in
    force, then the daily job past the last day."""
    while (n := run.book.draft) is not None:
        assert n < 9, "the drafts never end"
        await run.play(("send",) if any(not c.held for c in run.book.waiting()) else ("cancel",))
    together = run.setting.axis in ("ahead", "past")  # signed the same day, or one by one
    for number, procedure in enumerate(run.book.procedures):
        if procedure.state != "sent" or procedure.effect is not None:
            continue
        effect = await run.sign(number)
        if not together:
            await run.advance(effect)
    days = [day for m in run.meters for day in Ledger(run.book, m).days()]
    days += [own.day for owns in run.book.meters for own in owns]
    await run.advance(max([*days, run.today]) + 5 * ONE)


# -- the oracles of the end --------------------------------------------------------------------


def _merged(stays: list[tuple[D, D | None]]) -> list[tuple[D, D | None]]:
    merged: list[tuple[D, D | None]] = []
    for start, end in sorted(stays, key=lambda s: s[0]):
        if merged and (last := merged[-1][1]) is not None and last >= start - ONE:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def oracle_rows(run: Run, meter: int, ledger: Ledger) -> list[str]:
    """2. At the end, the days the rows show."""
    got = _merged(
        [
            (r.start, r.end)
            for r in run.rows
            if r.meter == meter and r.status in (5, 6, 7) and r.start
        ]
    )
    wanted = _merged(ledger.stays())
    return [] if got == wanted else [f"in on {got}, wanted {wanted}"]


async def oracle_told(run: Run, meter: int, ledger: Ledger) -> list[str]:
    """3. One "meter active" per entry that brings the meter in, on that day.
    When a take-back does, the entry is an older one, told on its own day:
    none, unless the meter was not in on that day (an exit in force with it)."""
    told = sorted(
        str(n.data["effective_date"])
        for n in await notifications_of(run.world.session, "admin_meter.active")
        if n.data.get("ean") == EAN[meter]
    )
    wanted = [
        (last.announced if last.effect == start else start).isoformat()
        for start, _end in ledger.stays()
        if (last := ledger.last(start)) is not None
        and (last.effect == start or ledger.last(last.effect) is not last)
    ]
    return [] if told == wanted else [f"told {told}, wanted {wanted}"]


async def oracle_record(run: Run, meter: int, ledger: Ledger) -> list[str]:
    """4. The CRM's record of the meter."""
    records = await run.records(meter)
    splits = run.own | {c.since for c in ledger.changes} | {c.day for c in ledger.changes}
    faults = [
        f"record split on {start}: {records}"
        for _id, _status, start, _end in records
        if start not in splits
    ]
    stays = ledger.stays()
    for start, end in stays:
        if start <= run.edited:
            continue  # active before a person changed it
        for _id, status, first, last in records:
            covers = first <= (end or datetime.date.max) and (last is None or last >= start)
            if covers and status != 1:
                faults.append(f"in from {start} to {end}, its record waits: {records}")
    for _id, status, first, _last in records:
        waited = any(a <= first and (b is None or first <= b) for a, b in run.waited[meter])
        if status == 1 and waited and not ledger.there(first):
            faults.append(f"record active from {first}, a day the meter is out: {stays}")
    return faults


async def follow(run: Run, shape: Shape) -> list[str]:
    """The correction and what comes next, to the end. The faults."""
    try:
        for act in (shape.correction, *shape.then):
            await run.play(act)
        await finish(run)
    except DivergedError as diverged:
        return [*run.faults, str(diverged)]
    run.waiting()
    faults = list(run.faults)
    for meter in run.meters:
        ledger = Ledger(run.book, meter)
        faults += [
            *oracle_rows(run, meter, ledger),
            *await oracle_told(run, meter, ledger),
            *await oracle_record(run, meter, ledger),
        ]
    return faults


def _log(shape: Shape, faults: list[str]) -> None:
    if os.environ.get("MATRIX_LOG"):
        with open(os.environ["MATRIX_LOG"], "a", encoding="utf-8") as log:
            log.write(f"{shape}\t{' | '.join(faults) or 'ok'}\n")


# -- the space ------------------------------------------------------------------------------------

SIZES = {
    "core": 7650,
    "ready": 762,
    "time": 1956,
    "untold": 7599,
    "order": 5241,
    "stage": 1380,
    "action": 2756,
    "late": 2354,
    "later": 450,
    "twice": 3987,
    "crossed": 2580,
    "two": 180,
}


#: What the parts leave out, in states (``correction_space.left_out``).
LEFT_OUT = {
    "ready: of 4 steps": 384,
    "time: of 4 steps": 398,
    "untold: of 4 steps": 8420,
    "stage: of 4 steps": 398,
    "action: of 4 steps": 302,
    "late: of 4 steps": 398,
    "later: of 4 steps": 238,
    "twice: of 3 steps": 66,
    "crossed: of 3 steps": 66,
    "two: of 3 steps": 110,
    "order: of 4 steps, all told": 1168,
    "late: of 3 steps, one deferred": 22,
}
#: Corrections of a shape played that crm-backend refuses.
REFUSED = 804


def test_the_space_and_the_world_share_their_day():
    assert NOW.date() == DAY


def test_the_size_of_the_space():
    """Recorded in the hand-over note. Every shape has a name of its own."""
    names = {part: [str(s) for s in shapes()] for part, shapes in space.PARTS.items()}

    assert {part: len(found) for part, found in names.items()} == SIZES
    assert all(len(set(found)) == len(found) for found in names.values())


def test_what_the_space_leaves_out():
    """Rule by rule: fewer shapes for another reason shows here, or above."""
    assert space.left_out() == LEFT_OUT
    assert space.refused() == REFUSED


@pytest.mark.parametrize("start", ["in", "out"])
def test_no_state_is_lost_among_the_games_of_the_same_letters(start):
    """``states`` goes on from the first game of each letters only. Going on
    from every book leads to no other letters, and to a book it has not only
    where ``others`` has it."""
    for n, told_no in ((1, True), (2, True), (3, True), (4, False)):
        games = [
            game for game, _acts in space._reached(start, n, told_no=told_no, same=space._history)
        ]
        letters = {space._pattern(game.letters) for game in games}
        known = space.states(start, n, told_no=told_no)

        assert len(letters) == len(known)
        assert len(games) == len(known) + len(space.others(start, n, told_no=told_no))


def test_every_shape_that_showed_a_defect_is_still_one():
    """Renamed or dropped, it would no more be always run."""
    names = {str(shape) for part in space.PARTS.values() for shape in part()}

    assert names >= space.FOUND


def test_a_filter_no_shape_answers_to_is_an_error(monkeypatch):
    monkeypatch.setenv("MATRIX_ONLY", "no_such_shape")

    with pytest.raises(ValueError, match="no_such_shape"):
        space.sample()


def _named(shapes: list[Shape]) -> str:
    return str(shapes[0]) + (f"_and_{len(shapes) - 1}" if len(shapes) > 1 else "")


@pytest.mark.parametrize(
    ("setting", "shapes"),
    [pytest.param(setting, shapes, id=_named(shapes)) for setting, shapes in space.sample()],
)
async def test_the_corrections_of(db_session, setting: Setting, shapes: list[Shape]):
    """Every correction of one setting: brought about once, each shape then
    played from there and undone."""
    try:
        before = await realise(db_session, setting)
    except DivergedError as diverged:
        for shape in shapes:
            _log(shape, [f"before it: {diverged}"])
        raise
    await db_session.commit()
    connection = await db_session.connection()
    failed = {}
    for shape in shapes:
        await db_session.commit()
        savepoint = await connection.begin_nested()
        run = replace(
            before,
            game=copy.deepcopy(before.game),
            faults=[],
            rows=list(before.rows),
            dossiers=dict(before.dossiers),
            waited=dict(before.waited),
        )
        faults = [*before.faults, *await follow(run, shape)]
        _log(shape, faults)
        if faults:
            failed[str(shape)] = faults
        await db_session.rollback()
        await savepoint.rollback()
        db_session.expire_all()
    assert failed == {}
