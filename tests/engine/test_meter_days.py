"""The days a meter's rows show, status after status, on the fake regulator:
the fourth review of the neighbouring defects (``engine.timeline``).

Every procedure is taken through each status of its route with the core told
after each (its EXCLUDE is the real one), then the real daily job runs. The
meter also has its CRM record (``meter_data``), which the core turns active on
an ACTIVE write only."""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from itertools import pairwise

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import text

from engine import effects
from engine.filing import refile_change
from ports.core_effects import EffectConflictError, EpisodeWrite
from ports.core_effects_sqlalchemy import SqlCoreEffects
from shared.const import ChangeStatus, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.test_corrections import (
    _audit_count,
    _corrected,
    _in_operation,
    _job,
    _member_with_a_user,
    _on,
    _states,
    _stays,
    _to_signed_from_sent,
)
from tests.engine.test_effects import _answer, _row, _rows, _state, _written
from tests.engine.test_known_entry import filed, known, synced
from tests.engine.test_moves import (
    ACTIVE,
    AUTHORIZED,
    DAY,
    ENDED,
    LEAVING,
    ONE,
    PENDING,
    TAKEN_BACK,
    TO_NOTIFY,
    WITHDRAWN,
    _entry,
    _exit,
    _filed,
    _plan,
    _step,
    _sync,
    _told,
)
from tests.engine.world import (
    EAN,
    NOW,
    World,
    add_meter,
    changes,
    dossier,
    make_world,
    procedures,
    route,
)
from tests.notifications import notifications_of

REGULATOR = int(RegulatoryStatus.PENDING_REGULATOR)
REFUSED = int(RegulatoryStatus.REFUSED)
TRACKED = (PENDING, REGULATOR, AUTHORIZED, ACTIVE)


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


async def _through(
    world: World, procedure: DossierModel, *, upto: str = "signed", signed: datetime.date = DAY
) -> list[tuple[str, dict]]:
    """``procedure`` through each status of its route up to ``upto``, the core
    told after each (``_sync`` asserts it took it). The rows seen at each."""
    seen = []
    procedure = await dossier(world, procedure.id)
    route = ["draft", "ready", "sent"]
    route += ["reviewed"] if procedure.variant == "full" else []
    route += ["accepted", "signed"]
    answers = {"reviewed": "review_ack", "accepted": "approval", "signed": "signed_return"}
    for status in route[route.index(str(procedure.step)) + 1 :]:
        if status in answers:
            await _answer(world, procedure, answers[status], day=signed)
        else:
            await _step(world, procedure, status)
        await _sync(world, procedure.id)
        seen.append((status, await _states(world)))
        if status == upto:
            break
    return seen


async def _effect(world: World, procedure: DossierModel) -> datetime.date:
    effect = (await dossier(world, procedure.id)).effective_date
    assert effect is not None
    return effect


async def _records(world: World) -> list[tuple]:
    """The meter's CRM records: (status, first day, last day)."""
    rows = await world.session.execute(
        text(
            "SELECT status, start_date, end_date FROM meter_data "
            "WHERE id_community = :c AND ean = :ean ORDER BY start_date"
        ),
        {"c": world.id_community, "ean": EAN[0]},
    )
    return [tuple(r) for r in rows]


async def _told_active(world: World) -> list[str]:
    return [
        n.data["effective_date"]
        for n in await notifications_of(world.session, "admin_meter.active")
    ]


async def _change_on(
    world: World, procedure: DossierModel, day: datetime.date, *, kind: str | None = None
) -> ChangeModel:
    (change,) = [
        c
        for c in await changes(world, procedure.id)
        if _on(c) == day and (kind is None or c.kind == kind)
    ]
    return change


# -- an exit filed before its entry is active ----------------------------------------


class TestAnExitFiledBeforeItsEntryIsActive:
    """In, sent; its exit filed before it is in force. The row is active from
    the entry's effect date, then leaving, then over, whatever its own day."""

    @pytest.mark.parametrize("own", [-20, 0, 90], ids=["before", "same-day", "after"])
    @pytest.mark.parametrize("filed_when", ["sent", "signed"])
    async def test_the_row_ends(self, world, own, filed_when):
        member = await _member_with_a_user(world)
        enters, leaves = DAY + own * ONE, DAY + 150 * ONE
        entry = await _filed(world, _entry(world, enters, member=member))
        # (after its entry is filed: the baseline's photo would have it)
        await add_meter(world, EAN[0], member=member, start=enters, end=leaves - ONE, status=3)
        await _through(world, entry, upto=filed_when)
        exit_ = await _filed(world, _exit(world, leaves, member=member))
        await _through(world, entry)
        begins = max(await _effect(world, entry), enters)

        await _job(world, await _effect(world, entry))
        await _through(world, exit_, signed=DAY + 40 * ONE)
        await _job(world, await _effect(world, exit_))
        for day in (begins, begins + ONE):
            await _job(world, day)
        leaving = (await _states(world))[entry.id]
        await _job(world, leaves)

        assert leaving == (LEAVING, begins, leaves - ONE)
        assert (await _states(world))[entry.id] == (ENDED, begins, leaves - ONE)
        assert (ACTIVE, begins.isoformat()) in await _written(world)
        assert await _told_active(world) == [begins.isoformat()]
        assert (1, begins, leaves - ONE) in await _records(world)
        tracked = await effects.tracked_dossiers(world.session, world.id_community)
        assert entry.id not in tracked
        assert exit_.id not in tracked


# -- an exit filed before the entry's first day -----------------------------------------


class TestAnExitPreparedBeforeTheFirstDay:
    """In force ahead of the entry's day, the exit still in a draft: authorised
    until the first day, written ACTIVE on it, leaving after."""

    async def test_it_is_written_active_on_its_first_day(self, world):
        enters, leaves = DAY + 120 * ONE, DAY + 200 * ONE
        await add_meter(world, EAN[0], start=enters, end=leaves - ONE, status=3)
        entry = await _filed(world, _entry(world, enters))
        await _through(world, entry)
        await _job(world, await _effect(world, entry))

        await _filed(world, _exit(world, leaves))
        waiting = _state(await _row(world, EAN[0]))[:3]
        records = await _records(world)
        await _job(world, enters)

        assert waiting == (AUTHORIZED, enters, leaves - ONE)  # an exit is on its way
        assert records == [(3, enters, leaves - ONE)]
        assert (ACTIVE, enters.isoformat()) in await _written(world)
        # The exit is only a draft: its day is not the GRD's yet.
        assert _state(await _row(world, EAN[0]))[:3] == (LEAVING, enters, None)
        assert await _records(world) == [(1, enters, leaves - ONE)]


# -- two procedures of one meter, status by status -----------------------------------------


class TestEveryStatusOfTwoProceduresOfOneMeter:
    """A meter's rows pending, at the regulator or authorised side by side:
    each keeps its own days, so the core refuses none of them."""

    D1, D2, D3 = DAY + 120 * ONE, DAY + 150 * ONE, DAY + 180 * ONE

    async def _never_overlap(self, seen: Sequence[tuple[str, dict[int, tuple]]]) -> None:
        for status, rows in seen:
            days = sorted(
                (start or datetime.date.min, end or datetime.date.max)
                for s, start, end in rows.values()
                if s in TRACKED
            )
            for (_s, end), (start, _e) in pairwise(days):
                assert end < start, (status, rows)

    @pytest.mark.parametrize("first", ["entry", "comeback"])
    async def test_an_entry_and_its_comeback_both_sent(self, world, first):
        """The entry and the comeback sent, the exit between them sent too:
        one of the two goes through the whole route while the other waits."""
        entry = await _filed(world, _entry(world, self.D1))
        await _through(world, entry, upto="sent")
        exit_ = await _filed(world, _exit(world, self.D2))
        await _through(world, exit_, upto="sent")
        comeback = await _filed(world, _entry(world, self.D3))
        seen = await _through(world, comeback, upto="sent")

        one, two = (entry, comeback) if first == "entry" else (comeback, entry)
        seen += await _through(world, one)
        await _job(world, await _effect(world, one))
        one_status = (await dossier(world, one.id)).status
        seen += await _through(world, two, signed=DAY + 20 * ONE)
        await _job(world, await _effect(world, two))
        await _through(world, exit_, signed=DAY + 25 * ONE)
        await _job(world, await _effect(world, exit_))
        for day in (self.D1, self.D2, self.D3):
            await _job(world, day)

        await self._never_overlap(seen)
        assert one_status == ProcedureStatus.IN_FORCE
        assert {s for _step, rows in seen for s, _f, _t in rows.values()} >= {REGULATOR, AUTHORIZED}
        assert await _states(world) == {
            entry.id: (ENDED, self.D1, self.D2 - ONE),
            comeback.id: (ACTIVE, self.D3, None),
        }

    async def test_the_first_of_three_steps_in_force_moved(self, world):
        """In, out, in, each in force ahead of its day; the first moved later.
        The corrective holds its take-back and its new day, beside the
        comeback authorised: nothing refused at any status, and its signed row
        ends the day before the exit."""
        moved = self.D1 + 10 * ONE
        steps = []
        for core_event in (
            _entry(world, self.D1),
            _exit(world, self.D2),
            _entry(world, self.D3),
        ):
            procedure = await _filed(world, core_event)
            await _through(world, procedure)
            await _job(world, await _effect(world, procedure))
            steps.append(procedure)
        entry, _exit_, comeback = steps
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", self.D3, TAKEN_BACK),
                ("in", self.D2, TAKEN_BACK),
                ("out", self.D1, TAKEN_BACK),
                ("in", moved, "configuration"),
                ("out", self.D2, "configuration"),
                ("in", self.D3, "configuration"),
            ),
        )
        corrective = (await procedures(world))[-1]

        seen = await _through(world, corrective, signed=DAY + 50 * ONE)
        effect = await _effect(world, corrective)
        assert effect < self.D1
        await _job(world, effect)
        for day in (self.D1, moved, self.D2, self.D3):
            await _job(world, day)

        await self._never_overlap(seen)
        shown = {status: rows[corrective.id] for status, rows in seen}
        own_days = (moved, self.D2 - ONE)
        assert shown == {
            "ready": (TO_NOTIFY, None, None),
            "sent": (PENDING, *own_days),
            "reviewed": (REGULATOR, *own_days),
            "accepted": (AUTHORIZED, *own_days),
            "signed": (AUTHORIZED, *own_days),
        }
        states = await _states(world)
        assert states[entry.id] == (WITHDRAWN, None, None)
        assert states[corrective.id] == (ENDED, *own_days)
        assert states[comeback.id] == (ACTIVE, self.D3, None)

    async def test_from_one_operation_into_another(self, world):
        """Authorised in one operation up to the day it moves to another:
        the second operation's row waits beside it at every status."""
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Nord"
        )
        entry = await _filed(world, _entry(world, self.D1))
        await _through(world, entry)
        await _job(world, await _effect(world, entry))
        exit_ = await _filed(world, _exit(world, self.D2))
        into = await _filed(world, _in_operation(_entry(world, self.D2), other))

        seen = await _through(world, into)
        await _job(world, await _effect(world, into))
        await _through(world, exit_, signed=DAY + 20 * ONE)
        await _job(world, await _effect(world, exit_))
        for day in (self.D1, self.D2):
            await _job(world, day)

        await self._never_overlap(seen)
        assert await _states(world) == {
            entry.id: (ENDED, self.D1, self.D2 - ONE),
            into.id: (ACTIVE, self.D2, None),
        }


# -- the CRM's records follow the GRD, write after write -----------------------------------


class TestARecordIsActiveOnlyWhileTheGrdHasTheMeter:
    """The core turns the waiting records of an ACTIVE row's days active, for
    good: billing and live data read an active record as a membership. In on
    D1, out on D2, back on D3, each in its procedure; the comeback's record
    must wait for its own entry to be in force, whatever is written before."""

    D1, D2, D3 = DAY + 30 * ONE, DAY + 90 * ONE, DAY + 180 * ONE

    async def _three(self, world: World, *, exit_: str) -> tuple[DossierModel, DossierModel]:
        """The entry signed, the exit ``exit_``, the comeback sent."""
        await add_meter(world, EAN[0], start=self.D1, end=self.D2 - ONE, status=3)
        await add_meter(world, EAN[0], start=self.D3, status=3)
        found = []
        for step, upto in (
            (_entry(world, self.D1), "signed"),
            (_exit(world, self.D2), exit_),
            (_entry(world, self.D3), "sent"),
        ):
            found.append(await _filed(world, step))
            await _through(world, found[-1], upto=upto)
        return found[0], found[1]

    async def test_an_entry_in_force_while_its_exit_is_only_signed(self, world):
        """Its row is written ACTIVE once, and only up to its last day."""
        entry, _out = await self._three(world, exit_="signed")
        since = self.D1
        for day in (await _effect(world, entry), since, since + ONE):
            await _job(world, day)

            assert await _records(world) in (
                [(3, since, self.D2 - ONE), (3, self.D3, None)],
                [(1, since, self.D2 - ONE), (3, self.D3, None)],
            )
        assert (await _records(world))[0][0] == 1
        assert (await _states(world))[entry.id] == (LEAVING, since, self.D2 - ONE)

    async def test_a_crash_between_the_core_and_the_exits_step(self, world, monkeypatch):
        """The exit signed after its day, in force on its effect date: the core
        has ENDED, the step is not taken. That morning's sync leaves the row as
        it is; the next day completes the step and writes the core no second
        time."""
        entry, out = await self._three(world, exit_="sent")
        await _job(world, self.D1)
        effect = await _to_signed_from_sent(world, out, day=self.D2)
        assert self.D2 < effect < self.D3 - ONE
        ended = (ENDED, self.D1, effect - ONE)
        real = effects.move_to_step

        async def crash(*_a, **_kw):
            raise RuntimeError("the worker died here")

        monkeypatch.setattr(effects, "move_to_step", crash)
        await _job(world, effect)
        assert (await dossier(world, out.id)).status == ProcedureStatus.SENT
        assert (await _states(world))[entry.id] == ended
        assert [r[0] for r in await _records(world)] == [1, 3]
        audits = await _audit_count(world)

        monkeypatch.setattr(effects, "move_to_step", real)
        await _job(world, effect + ONE)

        assert (await dossier(world, out.id)).status == ProcedureStatus.IN_FORCE
        assert (await _states(world))[entry.id] == ended
        assert [r[0] for r in await _records(world)] == [1, 3]
        assert await _audit_count(world) == audits

    async def test_the_row_of_another_operation_gets_its_days_back(self, world):
        """In one operation until it moves to another: written ACTIVE first,
        the first operation's row pushes the pending one of the second aside
        for that write only, whichever the sync started from."""
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Nord"
        )
        await add_meter(world, EAN[0], start=self.D1, end=self.D2 - ONE, status=3)
        entry = await _filed(world, _entry(world, self.D1))
        await _through(world, entry)
        await _job(world, await _effect(world, entry))
        await _filed(world, _exit(world, self.D2))
        into = await _filed(world, _in_operation(_entry(world, self.D2), other))
        await _through(world, into, upto="sent")

        await _sync(world, entry.id, on=self.D1)

        states = await _states(world)
        assert states[entry.id] == (LEAVING, self.D1, None)
        assert states[into.id] == (PENDING, None, None)  # alone among the tracked again


# -- the port: as many statements as rows -----------------------------------------------


class TestThePortsStatements:
    async def _count(self, world: World, meters: int, *, rows: int = 1) -> int:
        """Statements sent to write ``rows`` tracked rows of each of
        ``meters`` meters, one before the other."""
        writes = [
            EpisodeWrite(
                id_sharing_operation=world.operation,
                subject_type=1,
                subject_ref=f"5414489{n:011d}",
                id_dossier_origin=9000 + row,
                regulatory_status=RegulatoryStatus.PENDING_GRD,
                valid_from=DAY + 30 * row * ONE,
                valid_to=DAY + (30 * row + 29) * ONE,
                regulatory_ref="9000",
            )
            for row in range(rows)
            for n in range(meters)
        ]
        engine = world.session.get_bind().engine
        sent = []

        def seen(_conn, _cursor, statement, *_rest):
            sent.append(statement)

        sqlalchemy_event.listen(engine, "before_cursor_execute", seen)
        try:
            await SqlCoreEffects(world.session).apply(
                world.id_community, writes, audit_payload={"test": "statements"}
            )
        finally:
            sqlalchemy_event.remove(engine, "before_cursor_execute", seen)
        return len(sent)

    async def test_they_grow_with_the_rows_not_with_their_square(self, world):
        hundred = await self._count(world, 100)
        three_hundred = await self._count(world, 300)

        assert three_hundred <= 2 * 300 + 10  # a check and a write each
        assert three_hundred <= 3 * hundred

    async def test_several_rows_of_each_meter(self, world):
        assert await self._count(world, 100, rows=3) <= 2 * 300 + 10


# -- a deferral that parts the steps of one row ----------------------------------------------


class TestADeferralKeepsEachStaysRow:
    """In on D1, out on D2, in on D3 in one draft: two rows. What is deferred
    goes to the next draft, and its entry keeps the row it was filed with."""

    D1, D2, D3 = DAY + 90 * ONE, DAY + 120 * ONE, DAY + 150 * ONE

    async def _split(self, world: World, *deferred: tuple[str, datetime.date]):
        """The draft with these steps deferred, sent as the API sends it: they
        are released into the next draft. Both then in force, day by day."""
        member = await _member_with_a_user(world)
        await add_meter(world, EAN[0], member=member, start=self.D1, end=self.D2 - ONE, status=3)
        first = await _filed(world, _entry(world, self.D1, member=member))
        await _filed(world, _exit(world, self.D2, member=member))
        await _filed(world, _entry(world, self.D3, member=member))
        for kind, day in deferred:
            change = await _change_on(world, first, day, kind=kind)
            change.status = int(ChangeStatus.DEFERRED)
            change.payload_json = {**change.payload_json, "deferred": {"by": "manager-1"}}
        await world.session.flush()
        await _sync(world, first.id)
        await _step(world, first, "ready")
        await _step(world, first, "sent")
        second = None
        for kind, day in deferred:
            change = await _change_on(world, first, day, kind=kind)
            second = await _released(world, change)
        assert second is not None
        await _sync(world, first.id, second.id)
        sent = await _stays(world)
        await _through(world, first)
        await _job(world, await _effect(world, first))
        return first, second, sent

    async def test_the_exit_and_the_comeback_deferred(self, world):
        first, second, sent = await self._split(
            world, ("meter_removed", self.D2), ("meter_added", self.D3)
        )
        assert sent[first.id, 1] == (LEAVING, None, None)  # its exit waits in the next draft
        await _job(world, self.D1)
        active = (await _stays(world))[first.id, 1]
        await _through(world, second, signed=self.D1)
        await _job(world, await _effect(world, second))
        for day in (self.D2, self.D3):
            await _job(world, day)

        assert active == (LEAVING, self.D1, None)  # a draft's day is not the GRD's yet
        assert (ACTIVE, self.D1.isoformat()) in await _written(world)
        assert await _stays(world) == {
            (first.id, 1): (ENDED, self.D1, self.D2 - ONE),
            (first.id, 2): (ACTIVE, self.D3, None),
        }
        assert await _told_active(world) == [self.D1.isoformat(), self.D3.isoformat()]
        assert await _records(world) == [(1, self.D1, self.D2 - ONE)]

    async def test_the_comeback_deferred_alone(self, world):
        first, second, sent = await self._split(world, ("meter_added", self.D3))
        # In then out, sent together: leaving, never active yet.
        assert sent[first.id, 1] == (LEAVING, None, None)
        await _through(world, second, signed=DAY + 20 * ONE)
        await _job(world, await _effect(world, second))
        for day in (self.D1, self.D2, self.D3):
            await _job(world, day)

        assert await _stays(world) == {
            (first.id, 1): (ENDED, self.D1, self.D2 - ONE),
            (first.id, 2): (ACTIVE, self.D3, None),
        }
        assert await _told_active(world) == [self.D1.isoformat(), self.D3.isoformat()]


async def _released(world: World, change: ChangeModel) -> DossierModel:
    """``ProcedureService._release_deferred``: into the family's next draft."""
    draft = await refile_change(
        world.session, world.plugin, change, day=DAY, region_of=lambda _code: 1
    )
    await world.session.flush()
    return draft


# -- who is told -----------------------------------------------------------------------------


class TestAMemberIsToldOnce:
    async def test_in_out_in_all_before_the_effect_date(self, world):
        member = await _member_with_a_user(world)
        procedure = await _filed(world, _entry(world, DAY - 30 * ONE, member=member))
        await _filed(world, _exit(world, DAY - 20 * ONE, member=member))
        await _filed(world, _entry(world, DAY - 10 * ONE, member=member))
        await _through(world, procedure)
        effect = await _effect(world, procedure)

        await _job(world, effect)
        await _job(world, effect + ONE)

        stays = await _stays(world)
        assert stays[procedure.id, 1][0] == WITHDRAWN  # no day was its own
        assert stays[procedure.id, 2] == (ACTIVE, effect, None)
        assert await _told_active(world) == [effect.isoformat()]

    async def test_a_past_first_day_corrected(self, world):
        """The meter active, its first day corrected in the CRM (a past day):
        the GRD is told [removed on the old day, added on the new one]; on the
        effect date the meter has not stopped being active."""
        member = await _member_with_a_user(world)
        was, now_on = DAY - 60 * ONE, DAY - 90 * ONE
        first = await _filed(world, _entry(world, was, member=member))
        await _through(world, first)
        since = await _effect(world, first)
        await _job(world, since)
        told = await _told_active(world)

        await _told(
            world,
            _exit(world, was, reason=TAKEN_BACK, correction="c", member=member),
            _entry(world, now_on, correction="c", member=member),
        )
        corrective = (await procedures(world))[-1]
        await _through(world, corrective, signed=since)
        effect = await _effect(world, corrective)
        await _job(world, effect)
        await _job(world, effect + ONE)

        assert told == [since.isoformat()]
        assert await _told_active(world) == told
        assert await _states(world) == {
            first.id: (ENDED, since, effect - ONE),
            corrective.id: (ACTIVE, effect, None),
        }


# -- known entries (already authorised, on a past day) --------------------------------------------


class TestAKnownEntryWhoseExitIsFiled:
    """crm-backend files the correction of a known entry's day as one event
    only while its row is ACTIVE. Its exit filed, the row reads leaving, and
    the general branch runs: both steps taken back, then announced again."""

    WAS, NOW_ON, LEAVES = DAY - 200 * ONE, DAY - 230 * ONE, DAY + 150 * ONE

    async def test_the_four_events_followed_to_the_end(self, world):
        member = await _member_with_a_user(world)
        entry = await filed(world, known(world, EAN[0], self.WAS, member=member))
        await _filed(world, _exit(world, self.LEAVES, member=member))
        leaving = (await _states(world))[entry.id]

        await _told(
            world,
            *[
                (_entry if kind == "in" else _exit)(
                    world, day, reason=reason, correction="c", member=member
                )
                for kind, day, reason in (
                    ("in", self.LEAVES, TAKEN_BACK),
                    ("out", self.WAS, TAKEN_BACK),
                    ("in", self.NOW_ON, "configuration"),
                    ("out", self.LEAVES, "configuration"),
                )
            ],
        )
        # The draft its take-back emptied is cancelled: the steps are in the next.
        corrective = (await procedures(world))[-1]
        held = [
            (c.kind, _on(c))
            for c in await changes(world, corrective.id)
            if c.status == int(ChangeStatus.ATTACHED)
        ]
        await _through(world, corrective)
        effect = await _effect(world, corrective)
        await _job(world, effect)
        in_force = await _states(world)
        await _job(world, self.LEAVES)

        assert leaving == (LEAVING, self.WAS, None)
        assert sorted(held) == sorted(
            [
                ("meter_removed", self.WAS),
                ("meter_added", self.NOW_ON),
                ("meter_removed", self.LEAVES),
            ]
        )
        assert in_force == {
            entry.id: (ENDED, self.WAS, effect - ONE),
            corrective.id: (LEAVING, effect, self.LEAVES - ONE),
        }
        assert (await _states(world))[corrective.id] == (ENDED, effect, self.LEAVES - ONE)
        assert await _told_active(world) == []  # it never stopped being active


class TestOneRefusedKnownEntry:
    """The community's known entries share a procedure: one the core refuses
    (the meter tracked in another operation) keeps its own row out, not the
    next ones."""

    async def test_the_others_are_written(self, world):
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Nord"
        )
        await SqlCoreEffects(world.session).apply(
            world.id_community,
            [
                EpisodeWrite(
                    id_sharing_operation=other,
                    subject_type=1,
                    subject_ref=EAN[0],
                    id_dossier_origin=9999,
                    regulatory_status=RegulatoryStatus.ACTIVE,
                    valid_from=None,
                    valid_to=None,
                    regulatory_ref="9999",
                )
            ],
            audit_payload={"test": "elsewhere"},
        )
        result = await route(world, known(world, EAN[0]))
        taken = await synced(world, *result.dossiers)
        result = await route(world, known(world, EAN[1]))
        later = await synced(world, *result.dossiers)
        (procedure_id,) = result.dossiers
        error = (await dossier(world, procedure_id)).effect_error_json
        await _job(world, NOW.date() + ONE)

        assert (taken, later) == (False, False)
        assert (await _row(world, EAN[1]))["regulatory_status"] == ACTIVE
        assert [e["regulatory_status"] for e in await _rows_of(world, EAN[0])] == [ACTIVE]
        assert error is not None
        assert error["subjects"] == [EAN[0]]  # who is blocked, still told

        # Out of the other operation: written by the next run.
        await world.session.execute(
            text("DELETE FROM regulatory_link_status WHERE id_dossier_origin = 9999")
        )
        assert await synced(world, procedure_id)
        assert (await _row(world, EAN[0]))["regulatory_status"] == ACTIVE

    async def test_a_core_naming_no_meter_fails_the_whole(self, world):
        """No meter to set aside: nothing written, tried again."""

        class Refusing(SqlCoreEffects):
            async def apply(self, *args, **kw):
                raise EffectConflictError(["?"])

        procedure = await _filed(world, _entry(world, DAY))
        await _step(world, procedure, "ready")
        await _step(world, procedure, "sent")
        assert not await synced(world, procedure.id, effects=Refusing(world.session))
        assert await _plan(world, procedure.id, on=DAY) != []


async def _rows_of(world: World, ean: str) -> list[dict]:
    return [r for r in await _rows(world) if r["subject_ref"] == ean]
