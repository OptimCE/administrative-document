"""Corrections of what was announced, followed to the last badge, on the
fake regulator: the second review of the neighbouring defects (the end of an
operation on a paired row, history left alone, the core's EXCLUDE, the
members told on the right day, the late writes, the baseline beside a pending
comeback, the widened corrections of crm-backend) and the real daily job."""

from __future__ import annotations

import dataclasses
import datetime
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from api.admin.service import AdminService
from core.notifications import NotificationService
from engine import effects
from engine.baseline import Choice, ChoiceIn, item_key
from engine.events import CoreEvent
from engine.lifecycle import ENGINE_ACTOR
from engine.routing import DuplicateEventError
from ports.core_effects import EffectConflictError, EpisodeWrite
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import Days, SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel
from shared.procedure_notifications import effect_applied
from tests.conftest import create_sharing_operation
from tests.engine.test_effects import _answer, _row, _rows, _state, _to_signed, _written
from tests.engine.test_end_of_operation import _ending_plugin
from tests.engine.test_known_entry import confirm
from tests.engine.test_moves import (
    ACTIVE,
    AUTHORIZED,
    DAY,
    ENDED,
    LATER,
    LEAVING,
    ONE,
    TAKEN_BACK,
    TO_NOTIFY,
    WITHDRAWN,
    _active,
    _defer,
    _entry,
    _exit,
    _filed,
    _flagged,
    _in_force,
    _morning,
    _moved,
    _plan,
    _send,
    _standing,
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
    event,
    make_world,
    procedures,
    route,
    set_subscription,
)
from tests.notifications import notifications_of
from worker.engine_jobs import run_daily_jobs


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


async def _member_with_a_user(world: World, auth_id: str = "mia") -> int:
    member = await world.session.scalar(
        text(
            "INSERT INTO member (name, member_type, status, id_community) "
            "VALUES ('Mia', 1, 1, :c) RETURNING id"
        ),
        {"c": world.id_community},
    )
    user = await world.session.scalar(
        text("INSERT INTO app_user (auth_user_id, email) VALUES (:a, :e) RETURNING id"),
        {"a": auth_id, "e": f"{auth_id}@example.be"},
    )
    await world.session.execute(
        text("INSERT INTO user_member_link (id_user, id_member) VALUES (:u, :m)"),
        {"u": user, "m": member},
    )
    return int(member)


async def _job(world: World, day: datetime.date):
    return await run_daily_jobs(
        registry=world.registry,
        local_session=world.session,
        crm_session=world.session,
        now=_morning(day),
        region_of=lambda _code: 1,
    )


async def _states(world: World) -> dict[int | tuple[int, int], tuple]:
    """By origin, or by (origin, stay) for a procedure holding several stays of
    the meter. A step taken back and announced again within a correction may
    leave a withdrawn row beside the one that counts: left out."""
    stays = await _stays(world)
    held: dict[int, list[int]] = {}
    for (origin, no), state in stays.items():
        held.setdefault(origin, []).append(no) if state[0] != WITHDRAWN else None
    found: dict[int | tuple[int, int], tuple] = {}
    for (origin, no), state in stays.items():
        live = held.get(origin, [])
        if len(live) > 1:
            found[origin, no] = state
        elif not live or no == live[0]:
            found[origin] = state
    return found


async def _stays(world: World) -> dict[tuple[int, int], tuple]:
    return {(r["id_dossier_origin"], r["episode_no"]): _state(r)[:3] for r in await _rows(world)}


async def _waits(world: World, first: datetime.date, last: datetime.date | None) -> None:
    """The CRM's own record of the meter's days, waiting for the GRD."""
    await add_meter(world, EAN[0], start=first, end=last, status=3)


def _corrected(
    world: World, correction: str, *steps: tuple[str, datetime.date, str]
) -> list[CoreEvent]:
    """One correction of crm-backend: (direction, day, reason) per event."""
    return [
        (_entry if kind == "in" else _exit)(world, day, reason=reason, correction=correction)
        for kind, day, reason in steps
    ]


# -- the CRM's own records, one run at a time ------------------------------------------


async def test_a_waiting_record_says_the_run_an_active_write_turns(world):
    """Two records in a row, a day out, two more: ``since`` is the day the real
    trigger is to be given to turn a waiting one, and it turns no other run."""
    days = [DAY + n * ONE for n in (0, 10, 20, 30, 40)]
    first, cut, out, back, again = days
    await add_meter(world, EAN[0], start=first, end=cut - ONE, status=1)
    await add_meter(world, EAN[0], start=cut, end=out - ONE, status=3)
    await add_meter(world, EAN[0], start=back, end=again - ONE, status=4)
    await add_meter(world, EAN[0], start=again, end=None, status=3)

    second_run = [Days(back, again - ONE, back), Days(again, None, back)]
    assert await _waiting(world) == [Days(cut, out - ONE, first), *second_run]
    write = EpisodeWrite(
        id_sharing_operation=world.operation,
        subject_type=1,
        subject_ref=EAN[0],
        id_dossier_origin=1,
        regulatory_status=ACTIVE,
        valid_from=first,
        valid_to=None,
        regulatory_ref=None,
    )
    core = SqlCoreEffects(world.session)
    await core.apply(world.id_community, [write], audit_payload={})
    assert await _waiting(world) == second_run
    write = dataclasses.replace(write, valid_from=back)
    await core.apply(world.id_community, [write], audit_payload={})
    assert await _waiting(world) == []


@pytest.mark.parametrize("fate", ["excluded", "refused"])
async def test_a_stay_goes_on_over_a_comeback_the_grd_never_had(world, fate):
    """In force; out for ten days, both steps in one procedure, which comes to
    nothing: the meter never left, the record after the gap is the stay's."""
    enters, leaves, back = (DAY + n * ONE for n in (35, 120, 130))
    await _waits(world, enters, leaves - ONE)
    entry = await _filed(world, _entry(world, enters))
    effective = await _to_signed(world, entry)
    await _in_force(world, entry, on=effective)
    await _sync(world, entry.id, on=enters)
    out = await _filed(world, _exit(world, leaves))
    await _waits(world, back, None)
    assert (await _filed(world, _entry(world, back))).id == out.id
    await _sync(world, out.id, on=enters)
    assert [(d.first, d.last) for d in await _waiting(world)] == [(back, None)]

    if fate == "excluded":
        for change in await changes(world):
            if change.id_dossier == out.id:
                change.status = int(ChangeStatus.EXCLUDED)
        await world.session.commit()
    else:
        await _send(world, out)
        await _answer(world, out, "review_ack")
        await _answer(world, out, "refusal")
    await _sync(world, out.id, on=enters)
    assert await _waiting(world) == []
    assert (await _states(world))[entry.id] == (ACTIVE, enters, None)


async def test_a_comeback_that_tells_the_grd_nothing_has_its_record_active_too(world, monkeypatch):
    """In force; the exit excluded by a manager; then the comeback is announced,
    and moved: nothing to file, the GRD has the meter. Its record is active all
    the same, and one that comes after the comeback was deleted is not."""
    enters, leaves, back = (DAY + n * ONE for n in (35, 120, 130))
    await _waits(world, enters, leaves - ONE)
    entry = await _filed(world, _entry(world, enters))
    effective = await _to_signed(world, entry)
    await _in_force(world, entry, on=effective)
    await _sync(world, entry.id, on=enters)
    out = await _filed(world, _exit(world, leaves))
    (exit_,) = [c for c in await changes(world) if c.id_dossier == out.id]
    exit_.status = int(ChangeStatus.EXCLUDED)
    await world.session.commit()
    await _sync(world, out.id, on=enters)

    async def told(*events: CoreEvent) -> tuple[int, ...]:
        for core_event in events:
            result = await route(world, core_event)
            assert result.outcome == EventOutcome.ALREADY_REFLECTED
        await world.session.commit()
        if result.to_sync:
            await _sync(world, *result.to_sync, on=enters)
        return result.to_sync

    async def record_from(day: datetime.date) -> None:
        await world.session.execute(
            text("DELETE FROM meter_data WHERE ean = :ean AND start_date > :last"),
            {"ean": EAN[0], "last": leaves},
        )
        await _waits(world, day, None)

    await record_from(back)
    assert await told(_entry(world, back)) == (out.id,)
    assert await _waiting(world) == []
    assert (await _states(world))[entry.id] == (ACTIVE, enters, None)

    sooner = back - 5 * ONE
    await record_from(sooner)
    moved = _corrected(world, "c1", ("out", back, TAKEN_BACK), ("in", sooner, "configuration"))
    assert await told(*moved) == (out.id,)
    assert await _waiting(world) == []
    # The worker may die before it told the core: the daily job looks at it,
    # however long ago its procedure was over.
    await _step(world, out, "cancelled")
    monkeypatch.setattr(effects, "_RECENTLY", -ONE)
    assert out.id in await effects.tracked_dossiers(world.session, world.id_community)

    assert await told(_exit(world, sooner, reason=TAKEN_BACK, correction="c2")) == ()
    await record_from(sooner)  # one whose event is on its way
    await _sync(world, entry.id, on=enters)
    assert await _waiting(world) == [Days(sooner, None, sooner)]


@pytest.mark.parametrize("fate", ["excluded", "refused", "told of later"])
async def test_the_stay_the_baseline_confirmed_goes_on_over_a_comeback_too(world, fate):
    """The same of a meter active before the module was on, as every meter of a
    community that starts: its row says the days the baseline gave it, and the
    record after the gap is active."""
    leaves, back = (DAY + n * ONE for n in (120, 130))
    await add_meter(world, EAN[0], start=DAY - 300 * ONE, end=leaves - ONE)
    service = AdminService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )
    await service.confirm_baseline(world.id_community, [], actor="user-1")
    ((origin, confirmed),) = (await _states(world)).items()

    out = await _filed(world, _exit(world, leaves))
    await _sync(world, out.id)
    if fate != "told of later":
        await _waits(world, back, None)
        assert (await _filed(world, _entry(world, back))).id == out.id
        await _sync(world, out.id)
    if fate == "refused":
        await _send(world, out)
        await _answer(world, out, "review_ack")
        await _answer(world, out, "refusal")
    else:
        for change in await changes(world):
            if change.id_dossier == out.id:
                change.status = int(ChangeStatus.EXCLUDED)
        await world.session.commit()
    await _sync(world, out.id)
    if fate == "told of later":
        await _waits(world, back, None)
        result = await route(world, _entry(world, back))
        assert result.outcome == EventOutcome.ALREADY_REFLECTED
        await world.session.commit()
        await _sync(world, *result.to_sync)

    assert await _waiting(world) == []
    assert (await _states(world))[origin] == confirmed


async def _waiting(world: World) -> list[Days]:
    found = await SqlEngineCrmRead(world.session).waiting_records(world.id_community, EAN[:1])
    return found.get((world.operation, EAN[0]), [])


# -- A1: the end of the operation ends a paired row too --------------------------------


async def test_the_end_of_its_operation_ends_an_entry_and_exit_of_one_procedure(
    db_session, tmp_path: Path
):
    world = await make_world(db_session, plugin=_ending_plugin(tmp_path))
    enters, leaves, ends = DAY + 35 * ONE, DAY + 120 * ONE, DAY + 60 * ONE
    pair = await _filed(world, _entry(world, enters))
    await _filed(world, _exit(world, leaves))
    effective = await _to_signed(world, pair)
    await _in_force(world, pair, on=effective)
    await _sync(world, pair.id, on=enters)
    assert _state(await _row(world, EAN[0]))[:3] == (LEAVING, enters, leaves - ONE)
    closed = await route(world, event(world, "operation.closed", payload={}))
    end = await dossier(world, closed.dossiers[0])
    await _step(world, end, "ready")
    await _step(world, end, "sent")

    refused = await effects.go_in_force(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        end.id,
        effective_date=ends,
        now=_morning(ends),
        to_step="in_force",
    )

    assert refused == []
    assert _state(await _row(world, EAN[0])) == (ENDED, enters, ends - ONE, str(end.id))


# -- A2: option A never rewrites a procedure in force before it ------------------------


async def _as_the_old_code_left_it(
    world: World, procedure_id: int, row: tuple, *, origin: int | None = None
) -> None:
    """What the code before option A left: no marks, and the row it wrote
    (``origin``: the row's procedure, this one by default)."""
    for change in await changes(world, procedure_id):
        change.payload_json = {
            k: v
            for k, v in change.payload_json.items()
            if k not in ("effect_day", "late_effect", "late_written")
        }
    await world.session.flush()
    await world.session.execute(
        text(
            "UPDATE regulatory_link_status SET regulatory_status = :s, valid_from = :f, "
            "valid_to = :t WHERE id_community = :c AND id_dossier_origin = :o"
        ),
        {
            "s": row[0],
            "f": row[1],
            "t": row[2],
            "c": world.id_community,
            "o": origin or procedure_id,
        },
    )


class TestHistoryIsLeftAlone:
    """A procedure in force before this engine: its changes carry no mark of
    their effect day, and their rows stay what the core holds, whatever the
    daily job, a plan or a sync of it does."""

    async def test_an_entry_dated_after_its_effect_date(self, world):
        enters = DAY + 40 * ONE
        procedure = await _filed(world, _entry(world, enters))
        effective = await _to_signed(world, procedure)
        await _in_force(world, procedure, on=effective)
        await _as_the_old_code_left_it(world, procedure.id, (ACTIVE, effective, None))

        tracked = await effects.tracked_dossiers(world.session, world.id_community)
        planned = await _plan(world, procedure.id, on=enters + 5 * ONE)
        await _sync(world, procedure.id, on=enters + 5 * ONE)
        await _job(world, enters + 6 * ONE)

        assert procedure.id not in tracked
        assert planned == []
        assert _state(await _row(world, EAN[0])) == (ACTIVE, effective, None, str(procedure.id))

    async def test_a_lone_exit_dated_after_its_effect_date(self, world):
        """The code before option A ended the row the day before the effect
        date, whatever the exit's own day: left so."""
        first = await _active(world)
        since = _state(await _row(world, EAN[0]))[1]
        leaves = LATER + 60 * ONE
        removal = await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, removal, day=LATER)
        await _in_force(world, removal, on=effective)
        old = (ENDED, since, effective - ONE)
        await _as_the_old_code_left_it(world, removal.id, old, origin=first.id)

        tracked = await effects.tracked_dossiers(world.session, world.id_community)
        planned = await _plan(world, removal.id, first.id, on=leaves + 5 * ONE)
        await _job(world, leaves + 6 * ONE)

        assert removal.id not in tracked
        assert planned == []
        assert _state(await _row(world, EAN[0]))[:3] == old

    async def test_an_entry_and_an_exit_of_one_procedure(self, world):
        procedure = await _filed(world, _entry(world, DAY + 35 * ONE))
        await _filed(world, _exit(world, DAY + 120 * ONE))
        effective = await _to_signed(world, procedure)
        await _in_force(world, procedure, on=effective)
        await _as_the_old_code_left_it(world, procedure.id, (WITHDRAWN, effective, None))

        planned = await _plan(world, procedure.id, on=DAY + 60 * ONE)

        assert planned == []
        assert _state(await _row(world, EAN[0]))[:3] == (WITHDRAWN, effective, None)

    async def test_an_entry_until_its_exit_ends_it_on_its_day(self, world):
        """Left alone from day to day, whatever day the entry's own was, until
        a later exit in force ends it: the day before the exit's own day."""
        enters, leaves = DAY + 40 * ONE, DAY + 150 * ONE
        entry = await _filed(world, _entry(world, enters))
        effective = await _to_signed(world, entry)
        await _in_force(world, entry, on=effective)
        await _as_the_old_code_left_it(world, entry.id, (ACTIVE, effective, None))
        for day in (effective + ONE, enters, enters + ONE):
            await _job(world, day)
        untouched = (await _states(world))[entry.id]
        audits = await _audit_count(world)

        exit_ = await _filed(world, _exit(world, leaves, at=NOW + 45 * ONE))
        effect = await _to_signed(world, exit_, day=DAY + 50 * ONE)
        await _job(world, effect)
        seen = {}
        for day in (leaves - ONE, leaves, leaves + ONE):
            await _job(world, day)
            seen[day] = (await _states(world))[entry.id]

        assert untouched == (ACTIVE, effective, None)
        assert audits < await _audit_count(world)
        assert seen == {
            leaves - ONE: (LEAVING, effective, leaves - ONE),
            leaves: (ENDED, effective, leaves - ONE),
            leaves + ONE: (ENDED, effective, leaves - ONE),
        }

    async def test_an_entry_whose_exit_is_taken_back_is_as_it_was(self, world):
        entry = await _filed(world, _entry(world, DAY))
        effective = await _to_signed(world, entry)
        await _in_force(world, entry, on=effective)
        await _as_the_old_code_left_it(world, entry.id, (ACTIVE, effective, None))
        before = _state(await _row(world, EAN[0]))

        leaves = DAY + 150 * ONE
        await _filed(world, _exit(world, leaves))
        leaving = (await _states(world))[entry.id]
        await _told(world, _entry(world, leaves, reason=TAKEN_BACK, correction="c"))

        assert leaving == (LEAVING, effective, None)
        assert _state(await _row(world, EAN[0])) == before


#: What the changes of a dev database may carry: the marks of each round.
MARKS_LEFT: dict[str, dict] = {
    "first-round": {"late_written": "2026-12-01"},
    "third-round": {
        "effect_day": "2026-12-20",
        "late_effect": "2026-12-20",
        "late_written": "2026-12-20",
        "late_told": "2026-12-20",
        "announced_again": 1,
        "takes_back": 999_999,
    },
    "a-day-not-written": {"effect_day": "2026-12-20", "late_effect": "2026-12-20"},
    "unreadable": {
        "effect_day": "soon",
        "late_effect": "soon",
        "announced_again": "again",
        "takes_back": "x",
    },
}


class TestMarksOfTheEarlierRounds:
    """None reached production; the dev database holds some. Nothing breaks on
    them, and the meter still ends on its day."""

    @pytest.mark.parametrize("left", MARKS_LEFT.values(), ids=MARKS_LEFT.keys())
    async def test_the_row_is_followed_all_the_same(self, world, left):
        entry = await _filed(world, _entry(world, DAY))
        effective = await _to_signed(world, entry)
        await _in_force(world, entry, on=effective)
        cancelled = await _filed(world, _exit(world, DAY + 90 * ONE))
        await _told(world, _entry(world, DAY + 90 * ONE, reason=TAKEN_BACK, correction="c0"))
        since = left.get("effect_day", "soon")
        since = effective if since == "soon" else datetime.date.fromisoformat(since)
        for change in await changes(world, entry.id):
            kept = {
                k: v
                for k, v in change.payload_json.items()
                if k not in ("effect_day", "late_effect", "late_written")
            }
            change.payload_json = {**kept, **left}
        for change in await changes(world, cancelled.id):
            if "taken_back" in change.payload_json:  # as first written: no ``deferred``
                marker = {**change.payload_json["taken_back"]}
                marker.pop("deferred")
                change.payload_json = {**change.payload_json, "taken_back": marker}
        await world.session.flush()

        leaves = DAY + 150 * ONE
        await _job(world, DAY + 60 * ONE)
        exit_ = await _filed(world, _exit(world, leaves, at=NOW + 61 * ONE))
        await _job(world, await _to_signed(world, exit_, day=DAY + 65 * ONE))
        await _told(
            world,
            _entry(world, leaves, reason=TAKEN_BACK, correction="c1", at=NOW + 95 * ONE),
            _exit(world, leaves, correction="c1", at=NOW + 95 * ONE),
        )
        await _job(world, leaves)

        assert (await _states(world))[entry.id] == (ENDED, since, leaves - ONE)


# -- A3: a paired row never blocks the meter's next procedure ---------------------------


class TestThePairAndTheCoresExclude:
    """The core refuses two rows of one EAN pending, authorised or active over
    overlapping days (a pending row has no dates: all of them)."""

    async def test_a_sent_exit_moved_twice(self, world):
        await _active(world)
        first = await _filed(world, _exit(world, DAY + 35 * ONE))
        await _send(world, first)
        d2, d3 = DAY + 70 * ONE, DAY + 100 * ONE
        await _told(
            world, *_moved(world, kind="exit", was=DAY + 35 * ONE, now_on=d2, correction="c1")
        )
        second = (await procedures(world))[-1]
        await _send(world, second)
        await _sync(world, second.id)

        await _told(world, *_moved(world, kind="exit", was=d2, now_on=d3, correction="c2"))
        third = (await procedures(world))[-1]
        await _send(world, third)
        await _sync(world, third.id)  # asserts the core took it

        assert third.id != second.id
        states = await _states(world)
        assert states[second.id][0] == LEAVING
        assert states[third.id][0] == LEAVING

    async def test_a_comeback_sent_while_a_pair_in_force_is_active(self, world):
        enters, leaves = DAY + 35 * ONE, DAY + 120 * ONE
        await _waits(world, enters, leaves - ONE)
        pair = await _filed(world, _entry(world, enters))
        await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, pair)
        await _in_force(world, pair, on=effective)
        await _sync(world, pair.id, on=enters)
        assert (ACTIVE, enters.isoformat()) in await _written(world)  # the alignment

        back = await _filed(world, _entry(world, leaves + 30 * ONE, at=NOW + 40 * ONE))
        await _send(world, back)
        await _sync(world, back.id, on=enters + 5 * ONE)  # asserts the core took it

        states = await _states(world)
        assert states[pair.id] == (LEAVING, enters, leaves - ONE)
        assert states[back.id][0] == int(RegulatoryStatus.PENDING_GRD)


# -- A4: a member is told when the meter really is active --------------------------------


class TestTheMemberIsToldOnTheRightDay:
    async def test_an_entry_dated_after_the_effect_date_on_its_day(self, world):
        member = await _member_with_a_user(world)
        enters = DAY + 40 * ONE
        procedure = await _filed(world, _entry(world, enters, member=member))
        effective = await _to_signed(world, procedure)
        await _job(world, effective)  # the effect pass: in force, authorised
        told_on_effect = await notifications_of(world.session, "admin_meter.active")

        await _job(world, enters)

        assert (await dossier(world, procedure.id)).status == ProcedureStatus.IN_FORCE
        assert told_on_effect == []
        (told,) = await notifications_of(world.session, "admin_meter.active")
        assert told.data["effective_date"] == enters.isoformat()

    async def test_settled_by_another_sync_it_is_told_once_by_the_job(self, world):
        member = await _member_with_a_user(world)
        enters = DAY + 40 * ONE
        procedure = await _filed(world, _entry(world, enters, member=member))
        effective = await _to_signed(world, procedure)
        await _in_force(world, procedure, on=effective)

        await _sync(world, procedure.id, on=enters)  # an action in the app that day
        await _job(world, enters + ONE)
        await _job(world, enters + 2 * ONE)

        (told,) = await notifications_of(world.session, "admin_meter.active")
        assert told.data["effective_date"] == enters.isoformat()

    async def test_once_when_its_correction_takes_effect_the_same_day(self, world):
        """Two days of the past, one effect date: the entry as first sent and
        the one that corrects it bring the meter in on the same day."""
        member = await _member_with_a_user(world)
        was, now_on = DAY - 40 * ONE, DAY - 30 * ONE
        first = await _filed(world, _entry(world, was, member=member))
        await _send(world, first)
        await _told(
            world,
            _exit(world, was, reason=TAKEN_BACK, correction="c", member=member),
            _entry(world, now_on, correction="c", member=member),
        )
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        effect = await _to_signed_from_sent(world, first, day=DAY + ONE)
        assert await _to_signed_from_sent(world, corrective, day=DAY + ONE) == effect

        await _job(world, effect)
        await _job(world, effect + ONE)

        for procedure in (first, corrective):
            assert (await dossier(world, procedure.id)).status == ProcedureStatus.IN_FORCE
        (told,) = await notifications_of(world.session, "admin_meter.active")
        assert told.data["effective_date"] == effect.isoformat()

    async def test_not_when_the_entry_and_its_take_back_take_effect_together(self, world):
        """A record of the past deleted once its entry was sent: both in force
        the same morning, the meter never is in."""
        member = await _member_with_a_user(world)
        was = DAY - 40 * ONE
        first = await _filed(world, _entry(world, was, member=member))
        await _send(world, first)
        await _told(world, _exit(world, was, reason=TAKEN_BACK, correction="c", member=member))
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        effect = await _to_signed_from_sent(world, first, day=DAY + ONE)
        assert await _to_signed_from_sent(world, corrective, day=DAY + ONE) == effect

        await _job(world, effect)
        await _job(world, effect + ONE)

        for procedure in (first, corrective):
            assert (await dossier(world, procedure.id)).status == ProcedureStatus.IN_FORCE
        assert await notifications_of(world.session, "admin_meter.active") == []

    async def test_once_when_the_take_back_of_its_exit_brings_it_in(self, world):
        """The exit in force before the entry it follows, then taken back: the
        meter is in for the first time the day the take-back takes effect."""
        member = await _member_with_a_user(world)
        enters, leaves = DAY - 40 * ONE, DAY - 10 * ONE
        entry = await _filed(world, _entry(world, enters, member=member))
        await _send(world, entry)
        out = await _filed(world, _exit(world, leaves, member=member))
        await _in_force(world, out, on=await _to_signed(world, out))
        await _told(world, _entry(world, leaves, reason=TAKEN_BACK, correction="c", member=member))
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        effect = await _to_signed_from_sent(world, entry, day=LATER)
        assert await _to_signed_from_sent(world, corrective, day=LATER) == effect

        await _job(world, effect)
        await _job(world, effect + ONE)

        (told,) = await notifications_of(world.session, "admin_meter.active")
        assert told.data["effective_date"] == effect.isoformat()

    async def test_never_for_the_entry_a_moved_exit_takes_back(self, world):
        member = await _member_with_a_user(world)
        await _active(world)
        notified = len(await notifications_of(world.session, "admin_meter.active"))
        first = await _filed(world, _exit(world, DAY + 35 * ONE, member=member))
        first_effect = await _to_signed(world, first)
        await _in_force(world, first, on=first_effect)
        moved_to = LATER + 60 * ONE
        await _told(
            world,
            _entry(world, DAY + 35 * ONE, reason=TAKEN_BACK, correction="c", member=member),
            _exit(world, moved_to, correction="c", member=member),
        )
        corrective = (await procedures(world))[-1]
        effect = await _to_signed(world, corrective, day=LATER)
        await _waits(world, DAY + 35 * ONE, moved_to - ONE)
        await _in_force(world, corrective, on=effect)

        await effect_applied(
            NotificationService(world.session),
            world.session,
            world.session,
            corrective.id,
            effective_date=effect,
        )

        assert _state(await _row(world, EAN[0], origin=corrective.id))[0] == LEAVING
        assert (ACTIVE, effect.isoformat()) in await _written(world)
        assert len(await notifications_of(world.session, "admin_meter.active")) == notified


# -- A5: the late write marked after the core took it; the baseline beside a comeback ----


async def test_a_late_change_is_marked_written_only_once_the_core_took_it(world, monkeypatch):
    enters = DAY + 40 * ONE
    procedure = await _filed(world, _entry(world, enters))
    effective = await _to_signed(world, procedure)
    await _in_force(world, procedure, on=effective)

    async def refuse(self, *_a, **_kw):
        raise EffectConflictError([EAN[0]])

    monkeypatch.setattr(SqlCoreEffects, "apply", refuse)
    refused = await effects.sync(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        world.id_community,
        [procedure.id],
        now=_morning(enters),
    )
    (change,) = await changes(world, procedure.id)

    assert refused is False
    assert "late_written" not in change.payload_json
    assert procedure.id in await effects.tracked_dossiers(world.session, world.id_community)


@pytest.mark.parametrize("core", ["takes_it", "refuses"])
async def test_going_in_force_after_its_day_marks_it_written_only_once_the_core_took_it(
    world, monkeypatch, core
):
    """A5a through ``go_in_force``: the effect run catches an entry whose day
    has already come; ``late_written`` only once the core holds it."""
    enters = DAY + 40 * ONE
    procedure = await _filed(world, _entry(world, enters))
    effective = await _to_signed(world, procedure)
    if core == "refuses":

        async def refuse(self, *_a, **_kw):
            raise EffectConflictError([EAN[0]])

        monkeypatch.setattr(SqlCoreEffects, "apply", refuse)

    refused = await effects.go_in_force(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        procedure.id,
        effective_date=effective,
        now=_morning(enters + 3 * ONE),
    )
    (change,) = await changes(world, procedure.id)

    if core == "refuses":
        assert refused == [EAN[0]]
        assert "late_written" not in change.payload_json
        assert (await dossier(world, procedure.id)).status != ProcedureStatus.IN_FORCE
    else:
        assert refused == []
        assert change.payload_json["late_written"] == (enters + 3 * ONE).isoformat()
        assert _state(await _row(world, EAN[0]))[:3] == (ACTIVE, enters, None)


async def test_confirming_active_a_meter_whose_exit_and_comeback_are_sent(db_session):
    world = await make_world(db_session)
    await add_meter(world, EAN[0])
    removal = await _filed(world, _exit(world, DAY + 35 * ONE))
    await _send(world, removal)
    back = await _filed(world, _entry(world, DAY + 70 * ONE, at=NOW + 30 * ONE))
    await _send(world, back)
    await _sync(world, removal.id, back.id)
    assert _state(await _row(world, EAN[0], origin=back.id))[0] == int(RegulatoryStatus.PENDING_GRD)

    await AdminService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    ).confirm_baseline(
        world.id_community,
        [
            ChoiceIn(
                item_key(1, world.operation, EAN[0]),
                Choice.ACTIVE,
                effective_date=datetime.date(2025, 6, 1),
            )
        ],
        actor="user-1",
    )

    baseline = [r for r in await _rows(world) if r["id_dossier_origin"] != back.id]
    assert [r["regulatory_status"] for r in baseline] == [LEAVING]


# -- A10: the widened corrections of crm-backend ------------------------------------


class TestAnEntryMovedWhileItsExitStands:
    """In on D1 and out on D2, both sent; the entry moved to D1'. crm-backend
    takes back everything from the first changed step to the end of the
    timeline, latest first, then announces it again: added D2 (the exit taken
    back), removed D1, added D1', removed D2, under one correction_id. The exit
    taken back and announced again unchanged leaves nothing new."""

    D1, D2, D1_MOVED = DAY + 35 * ONE, LATER + 60 * ONE, DAY + 63 * ONE

    async def _correct(self, world: World) -> None:
        await _told(
            world,
            *_corrected(
                world,
                str(uuid.uuid4()),
                ("in", self.D2, TAKEN_BACK),
                ("out", self.D1, TAKEN_BACK),
                ("in", self.D1_MOVED, "configuration"),
                ("out", self.D2, "configuration"),
            ),
        )

    @pytest.mark.parametrize("procedures_sent", [1, 2], ids=["one-procedure", "two"])
    async def test_followed_to_the_last_badge(self, world, procedures_sent):
        first = await _filed(world, _entry(world, self.D1))
        if procedures_sent == 2:
            first_effect = await _to_signed(world, first)
            second = await _filed(world, _exit(world, self.D2))
            await _to_signed(world, second)
            sent = [first, second]
        else:
            await _filed(world, _exit(world, self.D2))
            first_effect = await _to_signed(world, first)
            sent = [first]
        for procedure in sent:
            await _in_force(world, procedure, on=first_effect)
        await _sync(world, first.id, on=self.D1)

        await self._correct(world)

        corrective = (await procedures(world))[-1]
        assert (await _standing(world))[-1] == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [("meter_removed", self.D1.isoformat()), ("meter_added", self.D1_MOVED.isoformat())],
        )
        effect = await _to_signed(world, corrective, day=LATER)
        assert self.D1_MOVED < effect < self.D2
        await _waits(world, self.D1_MOVED, self.D2 - ONE)
        await _in_force(world, corrective, on=effect)
        in_force = (await _states(world))[corrective.id]
        await _job(world, self.D2)
        last = (await _states(world))[corrective.id]

        assert in_force == (LEAVING, effect, self.D2 - ONE)
        assert (ACTIVE, effect.isoformat()) in await _written(world)
        assert last == (ENDED, effect, self.D2 - ONE)
        assert (await _states(world))[first.id] == (ENDED, self.D1, effect - ONE)

    @pytest.mark.parametrize("procedures_sent", [1, 2], ids=["one-procedure", "two"])
    async def test_signed_after_the_exit_day(self, world, procedures_sent):
        """The corrective takes effect after D2: the meter was in from D1 to
        D2 - 1 by the GRD; its new entry comes after its exit (the exit is
        later in the sequence) and withdraws, the first row keeps its end."""
        first = await _filed(world, _entry(world, self.D1))
        if procedures_sent == 2:
            await _in_force(world, first, on=await _to_signed(world, first))
            second = await _filed(world, _exit(world, self.D2))
            await _in_force(world, second, on=await _to_signed(world, second))
        else:
            await _filed(world, _exit(world, self.D2))
            await _in_force(world, first, on=await _to_signed(world, first))
        await _sync(world, first.id, on=self.D1)
        await self._correct(world)
        corrective = (await procedures(world))[-1]

        effect = await _to_signed(world, corrective, day=self.D2 + 5 * ONE)
        await _in_force(world, corrective, on=effect)
        await _job(world, effect + ONE)

        assert effect >= self.D2
        states = await _states(world)
        assert states[first.id] == (ENDED, self.D1, self.D2 - ONE)
        assert states[corrective.id][0] == WITHDRAWN


class TestThreeStepsInADraft:
    """In on D1, out on D2, in on D3, still in a draft; the first entry moved
    to D1'. Taken back latest first, then announced again."""

    D1, D2, D3, D1_MOVED = (
        DAY + 35 * ONE,
        DAY + 63 * ONE,
        DAY + 91 * ONE,
        DAY + 42 * ONE,
    )

    async def _steps(self, world: World):
        draft = await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        return draft

    def _correction(self, world: World, correction: str):
        return _corrected(
            world,
            correction,
            ("out", self.D3, TAKEN_BACK),
            ("in", self.D2, TAKEN_BACK),
            ("out", self.D1, TAKEN_BACK),
            ("in", self.D1_MOVED, "configuration"),
            ("out", self.D2, "configuration"),
            ("in", self.D3, "configuration"),
        )

    async def test_the_draft_ends_with_the_three_steps_and_the_meter_in(self, world):
        await self._steps(world)

        await _told(world, *self._correction(world, str(uuid.uuid4())))

        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_added", self.D1_MOVED.isoformat()),
                    ("meter_removed", self.D2.isoformat()),
                    ("meter_added", self.D3.isoformat()),
                ],
            )
        ]
        # Nobody was told of the two entries as first filed: they keep their rows.
        stays = await _stays(world)
        assert [s[0] for s in stays.values()] == [TO_NOTIFY, TO_NOTIFY]

    async def test_each_deferred_step_keeps_its_deferral(self, world):
        draft = await self._steps(world)
        steps = await changes(world, draft.id)
        for change in steps:
            change.status = int(ChangeStatus.DEFERRED)
            change.payload_json = {**change.payload_json, "deferred": {"by": f"m{change.id}"}}
        await world.session.flush()
        originals = [f"m{c.id}" for c in steps]
        notes = []  # what filing reported

        await _told(world, *self._correction(world, str(uuid.uuid4())), notes=notes)

        held = [
            (c.kind, c.payload_json["effective_date"], c.payload_json["deferred"]["by"])
            for c in await changes(world)
            if c.status == int(ChangeStatus.DEFERRED)
        ]
        assert [(k, d) for k, d, _by in held] == [
            ("meter_added", self.D1_MOVED.isoformat()),
            ("meter_removed", self.D2.isoformat()),
            ("meter_added", self.D3.isoformat()),
        ]
        assert [by for _k, _d, by in held] == originals
        assert [n.action for n in notes] == ["deferral_carried"] * 3


# -- A11: the real daily job; the cut of rule 4 ------------------------------------------


class TestTheDailyJobWritesALateChange:
    async def test_on_its_day_a_skipped_day_and_twice_the_same_day(self, world):
        enters, leaves = DAY + 40 * ONE, DAY + 75 * ONE
        await _waits(world, enters, leaves - ONE)
        procedure = await _filed(world, _entry(world, enters))
        await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, procedure)

        await _job(world, effective)
        at_effect = _state(await _row(world, EAN[0]))[:3]
        await _job(world, enters + 3 * ONE)  # the job did not run on ``enters``
        caught_up = _state(await _row(world, EAN[0]))[:3]
        audits = await _audit_count(world)
        await _job(world, enters + 3 * ONE)  # twice the same day
        again = (_state(await _row(world, EAN[0]))[:3], await _audit_count(world))
        await _job(world, leaves + 2 * ONE)
        after_exit = _state(await _row(world, EAN[0]))[:3]

        assert (await dossier(world, procedure.id)).status == ProcedureStatus.IN_FORCE
        assert at_effect == (AUTHORIZED, enters, leaves - ONE)
        assert caught_up == (LEAVING, enters, leaves - ONE)
        assert (ACTIVE, enters.isoformat()) in await _written(world)
        assert again == (caught_up, audits)  # nothing left to write
        assert after_exit == (ENDED, enters, leaves - ONE)
        assert procedure.id not in await effects.tracked_dossiers(world.session, world.id_community)

    async def test_a_lone_exit_dated_after_the_effect_date(self, world):
        await _active(world)
        since = _state(await _row(world, EAN[0]))[1]
        leaves = LATER + 60 * ONE
        removal = await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, removal, day=LATER)

        await _job(world, effective)
        before = _state(await _row(world, EAN[0]))[:3]
        await _job(world, leaves + 4 * ONE)

        assert before == (LEAVING, since, leaves - ONE)
        assert _state(await _row(world, EAN[0]))[:3] == (ENDED, since, leaves - ONE)


def _on(change: ChangeModel) -> datetime.date | None:
    day = change.payload_json.get("effective_date")
    return datetime.date.fromisoformat(str(day)[:10]) if day else None


async def test_a_procedure_whose_effect_error_was_cleared_is_no_longer_tracked(world):
    """``effect_error_json`` cleared is JSON null, not SQL NULL: the daily
    job stopped re-planning it only when the column is SQL NULL."""
    procedure = await _filed(world, _entry(world, DAY + 40 * ONE))
    await _in_force(world, procedure, on=await _to_signed(world, procedure))
    await _job(world, DAY + 41 * ONE)
    await effects.record_effect_error(
        world.session, [procedure.id], {"kind": "sync", "code": "exclude"}, kind="sync"
    )
    tracked_with_error = await effects.tracked_dossiers(world.session, world.id_community)
    await effects.record_effect_error(world.session, [procedure.id], None, kind="sync")

    assert procedure.id in tracked_with_error
    assert procedure.id not in await effects.tracked_dossiers(world.session, world.id_community)


async def _audit_count(world: World) -> int:
    count = await world.session.scalar(
        text("SELECT count(*) FROM audit_log WHERE id_community = :c"), {"c": world.id_community}
    )
    return int(count or 0)


# -- A11: what the reviewers found untested ----------------------------------------


class TestCarryOver:
    async def test_a_redelivered_re_announcement_files_nothing_twice(self, world):
        enters = DAY + 35 * ONE
        draft = await _filed(world, _entry(world, enters))
        await _defer(world, draft)
        take_back, again = _moved(
            world, kind="entry", was=enters, now_on=DAY + 63 * ONE, correction="c"
        )
        await _told(world, take_back, again)
        before = [
            (c.id, c.status, c.id_dossier, dict(c.payload_json)) for c in await changes(world)
        ]

        with pytest.raises(DuplicateEventError):
            await route(world, again)

        assert [
            (c.id, c.status, c.id_dossier, dict(c.payload_json)) for c in await changes(world)
        ] == before

    async def test_two_corrections_in_a_row_keep_the_first_deferral(self, world):
        d1, d2, d3 = DAY + 35 * ONE, DAY + 63 * ONE, DAY + 91 * ONE
        draft = await _filed(world, _entry(world, d1))
        deferred = await _defer(world, draft)
        notes = []  # what filing reported

        await _told(
            world, *_moved(world, kind="entry", was=d1, now_on=d2, correction="c1"), notes=notes
        )
        await _told(
            world, *_moved(world, kind="entry", was=d2, now_on=d3, correction="c2"), notes=notes
        )

        (held,) = [c for c in await changes(world) if c.status == int(ChangeStatus.DEFERRED)]
        assert held.payload_json["effective_date"] == d3.isoformat()
        assert held.payload_json["deferred"] == deferred.payload_json["deferred"]
        assert [n.action for n in notes] == ["deferral_carried", "deferral_carried"]

    async def test_a_take_back_of_a_draft_step_announced_again_unchanged(self, world):
        """A step still in a draft, taken back and announced again unchanged
        (the later steps of a widened correction): the draft holds it once."""
        await _filed(world, _entry(world, DAY + 35 * ONE))

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", DAY + 35 * ONE, TAKEN_BACK),
                ("in", DAY + 35 * ONE, "configuration"),
            ),
        )

        assert outcomes == [EventOutcome.ROUTED] * 2
        assert await _standing(world) == [
            ("FAKE_CHANGE", ProcedureStatus.DRAFT, [("meter_added", (DAY + 35 * ONE).isoformat())])
        ]


# -- third review: corrections that carry later steps -----------------------------------


class TestAnEntryAnnouncedAgainAfterItsExit:
    """B1. In on D1, out on D2, in on D3, sent in one procedure; D1 moved to
    D1'. The exit taken back and announced again unchanged cancels its
    take-back; the entry on D3 announced again must cancel its own, not be
    skipped as already filed (the entry on D1' in the draft is a live
    addition too)."""

    D1, D2, D3, D1_MOVED = DAY + 35 * ONE, DAY + 63 * ONE, DAY + 91 * ONE, DAY + 42 * ONE

    async def test_the_corrective_draft_holds_only_the_moved_entry(self, world):
        sent = await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        await _send(world, sent)

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", self.D3, TAKEN_BACK),
                ("in", self.D2, TAKEN_BACK),
                ("out", self.D1, TAKEN_BACK),
                ("in", self.D1_MOVED, "configuration"),
                ("out", self.D2, "configuration"),
                ("in", self.D3, "configuration"),
            ),
        )

        assert outcomes == [EventOutcome.ROUTED] * 6
        assert (await _standing(world))[-1] == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [("meter_removed", self.D1.isoformat()), ("meter_added", self.D1_MOVED.isoformat())],
        )


class TestALiveEntryOwnsTheCorrectiveRow:
    """B2. Active, then out on D1 and back on D2, in force in one procedure;
    the exit moved later, to D1'. The corrective draft holds the exit's
    take-back (an entry on D1) and its new date; the comeback announced again
    unchanged cancels its take-back there, and both cancelled rows are pinned
    on the corrective's row. Its live entry owns that row, not the cancelled
    twin (which withdrew it)."""

    D1, D1_MOVED, D2 = DAY + 130 * ONE, DAY + 160 * ONE, DAY + 200 * ONE

    async def test_followed_to_the_last_badge(self, world):
        first = await _active(world)
        since = (await dossier(world, first.id)).effective_date
        pair = await _filed(world, _exit(world, self.D1))
        await _filed(world, _entry(world, self.D2))
        await _in_force(world, pair, on=await _to_signed(world, pair))

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", self.D2, TAKEN_BACK),
                ("in", self.D1, TAKEN_BACK),
                ("out", self.D1_MOVED, "configuration"),
                ("in", self.D2, "configuration"),
            ),
        )
        corrective = (await procedures(world))[-1]
        drafted = (await _standing(world))[-1]
        in_draft = _state(await _row(world, EAN[0], origin=corrective.id))[0]
        effect = await _to_signed(world, corrective, day=DAY + 30 * ONE)
        await _in_force(world, corrective, on=effect)
        for day in (self.D1, self.D1_MOVED, self.D2):
            await _job(world, day)

        assert drafted == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [("meter_added", self.D1.isoformat()), ("meter_removed", self.D1_MOVED.isoformat())],
        )
        assert in_draft == TO_NOTIFY
        assert effect < self.D1
        states = await _states(world)
        assert states[first.id] == (ENDED, since, self.D1 - ONE)
        assert states[corrective.id] == (ENDED, self.D1, self.D1_MOVED - ONE)
        assert states[pair.id] == (ACTIVE, self.D2, None)


class TestADeferralFollowsItsOwnStep:
    """B3. A deferral follows its own step: the identical one first, else the
    step that replaces it (the moved one), never another."""

    D1, D2, D3, D1_MOVED = (
        DAY + 35 * ONE,
        DAY + 63 * ONE,
        DAY + 91 * ONE,
        DAY + 42 * ONE,
    )

    async def _deferred(self, world: World, day: datetime.date) -> str:
        (change,) = [c for c in await changes(world) if _on(c) == day]
        change.status = int(ChangeStatus.DEFERRED)
        change.payload_json = {**change.payload_json, "deferred": {"by": "manager-7"}}
        await world.session.flush()
        return "manager-7"

    def _correction(self, world: World, first: datetime.date, moved: datetime.date):
        return _corrected(
            world,
            "c",
            ("out", self.D3, TAKEN_BACK),
            ("in", self.D2, TAKEN_BACK),
            ("out", first, TAKEN_BACK),
            ("in", moved, "configuration"),
            ("out", self.D2, "configuration"),
            ("in", self.D3, "configuration"),
        )

    async def test_the_third_step_deferred_keeps_it_the_moved_first_one_does_not(self, world):
        await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        by = await self._deferred(world, self.D3)
        notes = []  # what filing reported

        await _told(world, *self._correction(world, self.D1, self.D1_MOVED), notes=notes)

        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_added", self.D1_MOVED.isoformat()),
                    ("meter_removed", self.D2.isoformat()),
                    ("meter_added", self.D3.isoformat(), "deferred"),
                ],
            )
        ]
        (held,) = [c for c in await changes(world) if c.status == int(ChangeStatus.DEFERRED)]
        assert held.payload_json["deferred"]["by"] == by
        assert [n.action for n in notes] == ["deferral_carried"]

    async def test_the_moved_first_step_deferred_keeps_it_the_third_one_does_not(self, world):
        """The moved step deferred (with the exit that answers it, as « Reporter »
        takes it along), the later identical entry attached: D1' arrives before
        D3 and takes D1's deferral, never D3's place. D3 comes back as it was,
        attached: the pair deferred before it leaves the GRD where it was."""
        await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        by = await self._deferred(world, self.D1)
        (first,) = [c for c in await changes(world) if _on(c) == self.D1]
        (exit_,) = [c for c in await changes(world) if _on(c) == self.D2]
        exit_.status = int(ChangeStatus.DEFERRED)
        exit_.payload_json = {
            **exit_.payload_json,
            "deferred": {"by": ENGINE_ACTOR, "waits_with": first.id},
        }
        await world.session.flush()
        notes = []  # what filing reported

        await _told(world, *self._correction(world, self.D1, self.D1_MOVED), notes=notes)

        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_added", self.D1_MOVED.isoformat(), "deferred"),
                    ("meter_removed", self.D2.isoformat(), "deferred"),
                    ("meter_added", self.D3.isoformat()),
                ],
            )
        ]
        held = {_on(c): c for c in await changes(world) if c.status == ChangeStatus.DEFERRED}
        assert held[self.D1_MOVED].payload_json["deferred"]["by"] == by
        assert held[self.D2].payload_json["deferred"]["by"] == ENGINE_ACTOR
        assert self.D3 not in held
        assert [n.action for n in notes] == ["deferral_carried", "deferral_carried"]

    @pytest.mark.parametrize("again", ["another-correction", "by-hand"])
    async def test_a_marker_left_unanswered_stays_so(self, world, again):
        """A deletion takes the step back and announces fewer: its marker is
        never answered by another correction (another id), nor by an entry
        made by hand later (no correction_id); the cancelled step stays
        cancelled and the new entry comes attached."""
        draft = await _filed(world, _entry(world, self.D1))
        await self._deferred(world, self.D1)
        await _told(world, _exit(world, self.D1, reason=TAKEN_BACK, correction="c1"))
        (deleted,) = [c for c in await changes(world, draft.id) if c.kind == "meter_added"]
        notes = []  # what filing reported

        await _told(
            world,
            _entry(
                world,
                self.D1,
                correction="c2" if again == "another-correction" else None,
                at=NOW + 20 * ONE,
            ),
            notes=notes,
        )

        await world.session.refresh(deleted)
        assert deleted.status == int(ChangeStatus.CANCELLED)
        assert deleted.payload_json["taken_back"]["deferred"] is True
        assert "answered_by" not in deleted.payload_json["taken_back"]
        assert notes == []
        assert (await _standing(world))[-1] == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [("meter_added", self.D1.isoformat())],
        )

    async def test_a_moved_step_whose_original_was_sent_takes_no_deferral(self, world):
        """In on D1 sent; out on D2 and in on D3 (deferred) in the next draft;
        D1 moved: the take-back of the sent entry cancels nothing, so the
        moved entry has no deferral to take, and D3 keeps its own."""
        sent = await _filed(world, _entry(world, self.D1))
        await _send(world, sent)
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        await self._deferred(world, self.D3)
        moved = self.D1 - 10 * ONE

        await _told(world, *self._correction(world, self.D1, moved))

        assert (await _standing(world))[-1] == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [
                ("meter_removed", self.D1.isoformat()),
                ("meter_added", moved.isoformat()),
                ("meter_removed", self.D2.isoformat()),
                ("meter_added", self.D3.isoformat(), "deferred"),
            ],
        )


class TestTheEarliestEndWins:
    """B4. In on D1 (one procedure) and out on D2 (another), in force; the
    entry moved to D1'. The exit in force ends the first row on D2 - 1,
    whatever was filed after it."""

    D1, D1_MOVED, D2 = DAY + 35 * ONE, DAY + 42 * ONE, DAY + 90 * ONE

    async def _in_and_out(self, world: World) -> DossierModel:
        first = await _filed(world, _entry(world, self.D1))
        effect = await _to_signed(world, first)
        await _in_force(world, first, on=effect)
        second = await _filed(world, _exit(world, self.D2))
        await _in_force(world, second, on=await _to_signed(world, second))
        for day in (self.D1, self.D2):
            await _job(world, day)
        return first

    def _correction(self, world: World):
        return _corrected(
            world,
            "c",
            ("in", self.D2, TAKEN_BACK),
            ("out", self.D1, TAKEN_BACK),
            ("in", self.D1_MOVED, "configuration"),
            ("out", self.D2, "configuration"),
        )

    async def test_a_correction_in_force_after_the_exit_keeps_its_end(self, world):
        first = await self._in_and_out(world)
        await _told(world, *self._correction(world))
        corrective = (await procedures(world))[-1]
        effect = await _to_signed(world, corrective, day=self.D2 + 10 * ONE)
        await _in_force(world, corrective, on=effect)
        await _job(world, effect + ONE)

        assert effect > self.D2
        assert (await _states(world))[first.id] == (ENDED, self.D1, self.D2 - ONE)

    async def test_a_take_back_still_in_a_draft_after_the_exit(self, world):
        """The corrective never sent: the exit's day passes, the first row
        ends then (it read leaving, with no end, before)."""
        first = await self._in_and_out(world)
        await _told(world, *self._correction(world))
        await _job(world, self.D2 + 30 * ONE)

        assert (await _states(world))[first.id] == (ENDED, self.D1, self.D2 - ONE)


class TestAPairWhoseEntryIsTakenBack:
    """B6. In on D1 and out on D2 in force in ONE procedure, before D1; the
    entry moved to D1'. The corrective, once sent, has a pending row: the
    pair's authorised row reads leaving beside it (the core's EXCLUDE refuses
    an authorised row beside a pending one), as in two procedures."""

    D1, D1_MOVED, D2 = DAY + 60 * ONE, DAY + 70 * ONE, DAY + 150 * ONE

    async def test_the_corrective_is_sent_signed_and_in_force(self, world):
        pair = await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _in_force(world, pair, on=await _to_signed(world, pair))
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", self.D2, TAKEN_BACK),
                ("out", self.D1, TAKEN_BACK),
                ("in", self.D1_MOVED, "configuration"),
                ("out", self.D2, "configuration"),
            ),
        )
        corrective = (await procedures(world))[-1]

        await _send(world, corrective)
        await _sync(world, corrective.id)
        sent = await _states(world)
        corrective = await dossier(world, corrective.id)
        if corrective.variant == "full":
            await _answer(world, corrective, "review_ack")
        await _answer(world, corrective, "approval")
        await _answer(world, corrective, "signed_return", day=DAY + 10 * ONE)
        effect = (await dossier(world, corrective.id)).effective_date
        assert effect is not None
        await _in_force(world, corrective, on=effect)
        for day in (self.D1, self.D1_MOVED, self.D2):
            await _job(world, day)

        assert sent[pair.id] == (LEAVING, None, None)  # no first day: never active
        assert effect < self.D1
        states = await _states(world)
        assert states[pair.id][0] == WITHDRAWN
        assert states[corrective.id] == (ENDED, self.D1_MOVED, self.D2 - ONE)


class TestTakesBackReadsTheSentStepOfItsDay:
    """B7. Out on D1 and back on D2 in force, out on D3 sent after them; the
    record from D1 deleted: the take-back of the exit on D1 (an entry) is no
    new entry for the member, though the latest exit sent is D3's."""

    D1, D2, D3 = DAY + 120 * ONE, DAY + 150 * ONE, DAY + 180 * ONE

    async def test_no_notice_for_it(self, world):
        await _active(world)
        out_and_back = await _filed(world, _exit(world, self.D1))
        await _filed(world, _entry(world, self.D2))
        await _in_force(world, out_and_back, on=await _to_signed(world, out_and_back))
        last = await _filed(world, _exit(world, self.D3))
        await _send(world, last)

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", self.D3, TAKEN_BACK),
                ("out", self.D2, TAKEN_BACK),
                ("in", self.D1, TAKEN_BACK),
                ("out", self.D3, TAKEN_BACK),
            ),
        )

        (taking_back,) = [
            c for c in await changes(world) if c.kind == "meter_added" and _on(c) == self.D1
        ]
        assert taking_back.payload_json["takes_back"] == next(
            c.id for c in await changes(world, out_and_back.id) if c.kind == "meter_removed"
        )


class TestAWidenedDeletion:
    """In on D1, out on D2, in on D3, sent; the record from D1 deleted:
    crm-backend takes back D3, D2 and D1, then announces D3 again
    (``configuration_deleted`` on both halves)."""

    D1, D2, D3 = DAY + 35 * ONE, DAY + 63 * ONE, DAY + 91 * ONE

    async def test_the_corrective_takes_back_the_first_two_steps(self, world):
        sent = await _filed(world, _entry(world, self.D1))
        await _filed(world, _exit(world, self.D2))
        await _filed(world, _entry(world, self.D3))
        await _send(world, sent)

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", self.D3, TAKEN_BACK),
                ("in", self.D2, TAKEN_BACK),
                ("out", self.D1, TAKEN_BACK),
                ("in", self.D3, TAKEN_BACK),
            ),
        )

        assert outcomes == [EventOutcome.ROUTED] * 4
        assert (await _standing(world))[-1] == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [("meter_added", self.D2.isoformat()), ("meter_removed", self.D1.isoformat())],
        )
        d3 = [c for c in await changes(world, sent.id) if _on(c) == self.D3]
        assert [c.status for c in d3] == [int(ChangeStatus.ATTACHED)]
        assert "announced_again" in d3[0].payload_json


def _in_operation(core_event: CoreEvent, operation: int) -> CoreEvent:
    return dataclasses.replace(
        core_event,
        aggregate_id=str(operation),
        payload={**core_event.payload, "id_sharing_operation": operation},
    )


class TestAMoveBetweenTwoOperations:
    """Out of the world's operation and into another on D1, both sent; the
    day corrected to D1'. crm-backend (``meter-correction-id.test.ts``):
    removed (other, D1), added (first, D1), removed (first, D1'), added
    (other, D1'), one correction. A take-back in one operation is never the
    twin of a step in the other: each operation's corrective holds its
    take-back and its new day."""

    D1, D1_MOVED = DAY + 60 * ONE, DAY + 75 * ONE

    async def test_each_operation_gets_its_own_corrective(self, world):
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Nord"
        )
        await _active(world)
        out = await _filed(world, _exit(world, self.D1))
        into = await _filed(world, _in_operation(_entry(world, self.D1), other))
        await _send(world, out)
        await _send(world, into)

        outcomes = await _told(
            world,
            _in_operation(_exit(world, self.D1, reason=TAKEN_BACK, correction="c"), other),
            _entry(world, self.D1, reason=TAKEN_BACK, correction="c"),
            _exit(world, self.D1_MOVED, correction="c"),
            _in_operation(_entry(world, self.D1_MOVED, correction="c"), other),
        )

        assert outcomes == [EventOutcome.ROUTED] * 4
        drafts = {
            p.id_sharing_operation: [
                (c.kind, c.payload_json["effective_date"])
                for c in await changes(world, p.id)
                if c.status == int(ChangeStatus.ATTACHED)
            ]
            for p in await procedures(world)
            if p.status == int(ProcedureStatus.DRAFT)
        }
        assert drafts == {
            world.operation: [
                ("meter_added", self.D1.isoformat()),
                ("meter_removed", self.D1_MOVED.isoformat()),
            ],
            other: [
                ("meter_removed", self.D1.isoformat()),
                ("meter_added", self.D1_MOVED.isoformat()),
            ],
        }
        originals = [*await changes(world, out.id), *await changes(world, into.id)]
        assert all("announced_again" not in c.payload_json for c in originals)

    @pytest.mark.parametrize("sent", [True, False], ids=["sent", "in drafts"])
    async def test_the_core_is_told_once_both_are_corrected(self, world, monkeypatch, sent):
        """The first operation is complete one event before the other, whose
        step is then taken back and not announced again yet."""
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Nord"
        )
        await _active(world)
        for core_event in (
            _exit(world, self.D1),
            _in_operation(_entry(world, self.D1), other),
        ):
            procedure = await _filed(world, core_event)
            if sent:
                await _send(world, procedure)
                await _sync(world, procedure.id)
        written: list[EpisodeWrite] = []
        real = SqlCoreEffects.apply

        async def apply(self, id_community, writes, **kwargs):
            written.extend(writes)
            return await real(self, id_community, writes, **kwargs)

        monkeypatch.setattr(SqlCoreEffects, "apply", apply)

        await _told(
            world,
            _in_operation(_exit(world, self.D1, reason=TAKEN_BACK, correction="c"), other),
            _entry(world, self.D1, reason=TAKEN_BACK, correction="c"),
            _exit(world, self.D1_MOVED, correction="c"),
            _in_operation(_entry(world, self.D1_MOVED, correction="c"), other),
        )

        rows = await _stays(world)
        assert written or not sent
        for write in written:
            told = (write.regulatory_status, write.valid_from, write.valid_to)
            assert told == rows[write.id_dossier_origin, write.episode_no]
        written.clear()
        await _sync(world, *[p.id for p in await procedures(world)])
        assert written == []


class TestAnEventThatComesAfterTheLastOne:
    """Set aside after too many failures, then replayed: the correction was
    over without it."""

    async def test_it_completes_the_correction_again(self, world):
        """Out and back in, both sent, the record deleted: the comeback's
        take-back comes last. The draft holds both, and the core knows."""
        out, back = DAY + 60 * ONE, DAY + 90 * ONE
        await _active(world)
        for core_event in (_exit(world, out), _entry(world, back)):
            await _send(world, await _filed(world, core_event))
        late, last = _flagged(
            _corrected(world, "c", ("out", back, TAKEN_BACK), ("in", out, TAKEN_BACK))
        )
        await _told(world, last, flagged=False)

        result = await route(world, late)

        drafts = [p.id for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
        assert drafts and set(drafts) <= set(result.to_sync)
        await _sync(world, *result.to_sync)
        told = await _stays(world)
        await _sync(world, *[p.id for p in await procedures(world)])
        assert await _stays(world) == told

    async def test_the_draft_it_empties_is_cancelled(self, world):
        """In, out and back in, in one draft, the records deleted. The comeback
        was still there when the last event was read, on its own."""
        days = [DAY + n * ONE for n in (30, 60, 90)]
        draft = await _filed(world, _entry(world, days[0]))
        await _filed(world, _exit(world, days[1]))
        await _filed(world, _entry(world, days[2]))
        late, *others = _flagged(
            _corrected(
                world,
                "c",
                ("out", days[2], TAKEN_BACK),
                ("in", days[1], TAKEN_BACK),
                ("out", days[0], TAKEN_BACK),
            )
        )
        await _told(world, *others, flagged=False)
        assert [held for *_, held in await _standing(world)] == [
            [("meter_added", days[2].isoformat())]
        ]

        await _told(world, late, flagged=False)

        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED


class TestAnExitMovedAfterTheModuleCameBack:
    """An exit sent, the module off then on: the new period's photo finds the
    meter there, and the manager says it is active. That exit is over."""

    @pytest.mark.parametrize("sent", [True, False], ids=["sent", "in a draft"])
    async def test_its_new_day_is_filed(self, world, sent):
        hour = datetime.timedelta(hours=1)
        key = item_key(1, world.operation, EAN[0])
        await add_meter(world, EAN[0])
        await confirm(world, ChoiceIn(key, Choice.ACTIVE))
        await _send(world, await _filed(world, _exit(world, DAY + 10 * ONE)))
        await set_subscription(world, active=False, at=NOW + hour)
        await route(world, _exit(world, DAY, ean=EAN[1], at=NOW + hour))
        await set_subscription(world, active=True, at=NOW + 2 * hour)
        await _filed(world, _entry(world, DAY, ean=EAN[1], at=NOW + 3 * hour))
        await confirm(world, ChoiceIn(key, Choice.ACTIVE))
        was, day = DAY + 40 * ONE, DAY + 60 * ONE
        leaving = await _filed(world, _exit(world, was, at=NOW + 4 * hour))
        if sent:
            await _send(world, leaving)

        outcomes = await _told(
            world,
            _entry(world, was, reason=TAKEN_BACK, correction="c", at=NOW + 5 * hour),
            _exit(world, day, correction="c", at=NOW + 5 * hour),
        )

        assert outcomes == [EventOutcome.ROUTED] * 2
        *_, (_family, status, held) = await _standing(world)
        assert status == ProcedureStatus.DRAFT
        assert held[-1] == ("meter_removed", day.isoformat())


class TestAnEntryOfADraftKeepsItsRow:
    """Moved as often as one likes before it is sent: nobody was ever told,
    and the core keeps one row for it."""

    @pytest.mark.parametrize("flagged", [True, False])
    async def test_moved_three_times(self, world, flagged):
        """Beside another meter: a crm-backend that does not say which event is
        the last would have an emptied draft cancelled, and another opened."""
        await _filed(world, _entry(world, DAY + 30 * ONE, ean=EAN[1]))
        draft = await _filed(world, _entry(world, DAY + 30 * ONE))
        for n in (1, 2, 3):
            was, day = (DAY + (30 + 10 * m) * ONE for m in (n - 1, n))
            await _told(
                world,
                *_corrected(world, f"c{n}", ("out", was, TAKEN_BACK), ("in", day, "configuration")),
                flagged=flagged,
            )

        rows = [r for r in await _rows(world) if r["subject_ref"] == EAN[0]]
        assert [(r["id_dossier_origin"], r["episode_no"], *_state(r)[:3]) for r in rows] == [
            (draft.id, 1, TO_NOTIFY, None, None)
        ]

    async def test_so_do_those_after_it(self, world):
        """In, out, in, out, in, in one draft; the first entry is moved."""
        days = [DAY + 30 * n * ONE for n in range(1, 6)]
        kinds = ["in", "out", "in", "out", "in"]
        for kind, day in zip(kinds, days, strict=True):
            draft = await _filed(world, (_entry if kind == "in" else _exit)(world, day))
        before = await _stays(world)
        inverse = {"in": "out", "out": "in"}
        taken_back = [
            (inverse[kind], day, TAKEN_BACK)
            for kind, day in reversed(list(zip(kinds, days, strict=True)))
        ]
        moved = [days[0] + 5 * ONE, *days[1:]]
        again = [(kind, day, "configuration") for kind, day in zip(kinds, moved, strict=True)]

        await _told(world, *_corrected(world, "c", *taken_back, *again))

        assert set(before) == {(draft.id, n) for n in (1, 2, 3)}
        assert await _stays(world) == before
        live = [c for c in await changes(world, draft.id) if c.status == ChangeStatus.ATTACHED]
        entries = [c for c in live if c.kind == "meter_added"]
        assert [c.payload_json["episode"]["no"] for c in entries] == [1, 2, 3]

    async def test_once_sent_its_new_day_has_a_row_of_its_own(self, world):
        sent = await _filed(world, _entry(world, DAY + 30 * ONE))
        await _send(world, sent)
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", DAY + 30 * ONE, TAKEN_BACK),
                ("in", DAY + 40 * ONE, "configuration"),
            ),
        )

        assert len(await _stays(world)) == 2

    async def test_excluded_by_hand_its_new_day_has_a_row_of_its_own(self, world):
        """The first row says what the manager decided of the first day."""
        await _filed(world, _entry(world, DAY + 30 * ONE, ean=EAN[1]))
        draft = await _filed(world, _entry(world, DAY + 30 * ONE))
        (entry,) = [c for c in await changes(world, draft.id) if c.subject_ref == EAN[0]]
        entry.status = int(ChangeStatus.EXCLUDED)
        entry.payload_json = {**entry.payload_json, "excluded": {"reason": "by hand"}}
        await world.session.flush()
        await _sync(world, draft.id)

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", DAY + 30 * ONE, TAKEN_BACK),
                ("in", DAY + 40 * ONE, "configuration"),
            ),
        )

        rows = [r for r in await _rows(world) if r["subject_ref"] == EAN[0]]
        assert [(r["id_dossier_origin"], r["episode_no"], _state(r)[0]) for r in rows] == [
            (draft.id, 1, WITHDRAWN),
            (draft.id, 2, TO_NOTIFY),
        ]

    async def test_beside_an_exit_the_core_had_no_row_for(self, world):
        """Out, sent while the core had no row of the meter; back in, out and
        back in, in one draft, the last one moved."""
        sent = await _filed(world, _exit(world, DAY + 10 * ONE))
        await _send(world, sent)
        await _sync(world, sent.id)
        for core_event in (
            _entry(world, DAY + 30 * ONE),
            _exit(world, DAY + 50 * ONE),
            _entry(world, DAY + 70 * ONE),
        ):
            draft = await _filed(world, core_event)
        before = await _stays(world)

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", DAY + 70 * ONE, TAKEN_BACK),
                ("in", DAY + 80 * ONE, "configuration"),
            ),
        )

        assert await _stays(world) == before
        assert set(before) == {(draft.id, 1), (draft.id, 2)}


class TestATwinIsOneCorrection:
    """A step announced again by ANOTHER correction is no twin: it undoes the
    take-back (the same day), but the original is not re-ordered."""

    D1 = DAY + 35 * ONE

    async def test_another_correction_id(self, world):
        sent = await _filed(world, _entry(world, self.D1))
        await _send(world, sent)

        await _told(world, _exit(world, self.D1, reason=TAKEN_BACK, correction="c1"))
        await _told(world, _entry(world, self.D1, correction="c2", at=NOW + 30 * ONE))

        (original,) = await changes(world, sent.id)
        assert "announced_again" not in original.payload_json
        assert [p[:2] for p in await _standing(world)] == [("FAKE_CHANGE", ProcedureStatus.SENT)]


# -- the stays of a procedure holding two entries of one meter --------------------------


class TestAProcedureHoldingTwoEntries:
    """In on D1, out on D2, in on D3, in ONE procedure: two stays, each with its
    row (``episode_no``), and its own record in the CRM. Each is active on its
    own days, and the members are told once per entry, on its day."""

    D1, D2, D3 = DAY + 60 * ONE, DAY + 90 * ONE, DAY + 120 * ONE

    async def _sent(self, world: World, member: int) -> DossierModel:
        await _waits(world, self.D1, self.D2 - ONE)
        await _waits(world, self.D3, None)
        procedure = await _filed(world, _entry(world, self.D1, member=member))
        await _filed(world, _exit(world, self.D2, member=member))
        await _filed(world, _entry(world, self.D3, member=member))
        return procedure

    async def _told_on(self, world: World) -> list[str]:
        return [
            n.data["effective_date"]
            for n in await notifications_of(world.session, "admin_meter.active")
        ]

    async def _rows_of(self, world: World, procedure: DossierModel) -> tuple:
        stays = await _stays(world)
        assert set(stays) == {(procedure.id, 1), (procedure.id, 2)}
        return stays[procedure.id, 1], stays[procedure.id, 2]

    async def _records(self, world: World) -> list[int]:
        """What the CRM says of each of the two: 1 active, 3 waiting."""
        found = await world.session.scalars(
            text("SELECT status FROM meter_data WHERE ean = :e ORDER BY start_date"),
            {"e": EAN[0]},
        )
        return list(found)

    async def test_before_it_is_in_force(self, world):
        """In a draft each entry is to notify; sent, the first one leaves (its
        exit is planned) and the second is pending. The core's EXCLUDE sees one
        pending row (``_sync`` asserts it took them)."""
        procedure = await self._sent(world, await _member_with_a_user(world))
        drafted = await self._rows_of(world, procedure)
        await _send(world, procedure)
        await _sync(world, procedure.id)

        assert [s[0] for s in drafted] == [TO_NOTIFY, TO_NOTIFY]
        assert await self._rows_of(world, procedure) == (
            (LEAVING, None, None),
            (int(RegulatoryStatus.PENDING_GRD), None, None),
        )

    async def test_day_by_day(self, world):
        member = await _member_with_a_user(world)
        procedure = await self._sent(world, member)
        effective = await _to_signed(world, procedure)
        seen, records = {}, {}
        days = (effective, self.D1, self.D1 + ONE, self.D2, self.D3, self.D3 + ONE)
        for day in days:
            await _job(world, day)
            seen[day] = await self._rows_of(world, procedure)
            records[day] = await self._records(world)
        tracked = await effects.tracked_dossiers(world.session, world.id_community)

        last = self.D2 - ONE
        to_come = (AUTHORIZED, self.D3, None)
        assert seen == {
            effective: ((AUTHORIZED, self.D1, last), to_come),
            self.D1: ((LEAVING, self.D1, last), to_come),
            self.D1 + ONE: ((LEAVING, self.D1, last), to_come),
            self.D2: ((ENDED, self.D1, last), to_come),
            self.D3: ((ENDED, self.D1, last), (ACTIVE, self.D3, None)),
            self.D3 + ONE: ((ENDED, self.D1, last), (ACTIVE, self.D3, None)),
        }
        # The comeback's record waits for its own day.
        assert records == dict(
            zip(days, ([3, 3], [1, 3], [1, 3], [1, 3], [1, 1], [1, 1]), strict=True)
        )
        assert await self._told_on(world) == [self.D1.isoformat(), self.D3.isoformat()]
        assert procedure.id not in tracked

    async def test_boundaries_crossed_in_one_run(self, world):
        """The job down from before D1 to after D3: the first stay is caught up
        as one that happened, its record active and its member told, late, with
        its own first day; the second is active."""
        member = await _member_with_a_user(world)
        procedure = await self._sent(world, member)
        effective = await _to_signed(world, procedure)
        await _job(world, effective)

        await _job(world, self.D3 + 3 * ONE)
        audits = await _audit_count(world)
        await _job(world, self.D3 + 3 * ONE)  # twice the same day

        assert await self._rows_of(world, procedure) == (
            (ENDED, self.D1, self.D2 - ONE),
            (ACTIVE, self.D3, None),
        )
        assert await self._records(world) == [1, 1]
        assert await self._told_on(world) == [self.D1.isoformat(), self.D3.isoformat()]
        written = await _written(world)
        assert written.count((ACTIVE, self.D1.isoformat())) == 1
        assert written.count((ACTIVE, self.D3.isoformat())) == 1
        assert await _audit_count(world) == audits
        assert procedure.id not in await effects.tracked_dossiers(world.session, world.id_community)

    async def test_in_the_middle_of_the_first_stay(self, world):
        member = await _member_with_a_user(world)
        procedure = await self._sent(world, member)
        await _job(world, await _to_signed(world, procedure))

        await _job(world, self.D1 + 5 * ONE)

        assert await self._rows_of(world, procedure) == (
            (LEAVING, self.D1, self.D2 - ONE),
            (AUTHORIZED, self.D3, None),
        )
        assert await self._records(world) == [1, 3]
        assert await self._told_on(world) == [self.D1.isoformat()]
        assert procedure.id in await effects.tracked_dossiers(world.session, world.id_community)

    async def test_an_entry_excluded_keeps_its_number(self, world):
        """The first entry excluded, with its exit: the comeback's row stays
        the second one, the first says what became of it."""
        procedure = await self._sent(world, await _member_with_a_user(world))
        await _sync(world, procedure.id)
        entry, _out, back = await changes(world, procedure.id)
        for change in (entry, _out):
            change.status = int(ChangeStatus.EXCLUDED)
        await world.session.flush()
        await _filed(world, _exit(world, self.D3 + 30 * ONE))
        await _filed(world, _entry(world, self.D3 + 60 * ONE))
        await _sync(world, procedure.id)

        stays = await _stays(world)
        assert {no: state[0] for (_origin, no), state in stays.items()} == {
            1: WITHDRAWN,
            2: TO_NOTIFY,
            3: TO_NOTIFY,
        }
        assert back.payload_json["episode"] == {"origin": procedure.id, "no": 2}

    async def test_in_force_before_this_engine_it_keeps_its_one_row(self, world):
        """No marks: the one row the core holds stays, and gets no other."""
        procedure = await self._sent(world, await _member_with_a_user(world))
        effective = await _to_signed(world, procedure)
        await _in_force(world, procedure, on=effective)
        await world.session.execute(
            text(
                "DELETE FROM regulatory_link_status WHERE id_dossier_origin = :o AND episode_no > 1"
            ),
            {"o": procedure.id},
        )
        old = (ACTIVE, effective, None)
        await _as_the_old_code_left_it(world, procedure.id, old)

        planned = await _plan(world, procedure.id, on=self.D1 + 5 * ONE)
        await _job(world, self.D1 + 6 * ONE)

        assert planned == []
        assert await _stays(world) == {(procedure.id, 1): old}


class TestAnExitSentMovedWhileItsComebackWaits:
    """Decision B, the smallest real case of two entries in one procedure: the
    meter active, its exit sent and in force, its comeback in a draft; the
    exit moved. The draft then holds the exit's take-back (an entry), the
    exit on its new day and the comeback: two entries, two rows. Moved later:
    in until the new exit (the take-back's row), out until the comeback, in
    from it. Moved earlier: the new exit rules from its day over the take-back
    (later in the sequence), whose row is withdrawn. The take-back is told
    nothing, the comeback once."""

    D1, D2 = DAY + 60 * ONE, DAY + 120 * ONE

    async def _corrected_exit(self, world: World, member: int, moved_to: datetime.date):
        await _told(
            world,
            *[
                (_entry if kind == "in" else _exit)(
                    world, day, reason=reason, correction="c", member=member
                )
                for kind, day, reason in (
                    ("out", self.D2, TAKEN_BACK),
                    ("in", self.D1, TAKEN_BACK),
                    ("out", moved_to, "configuration"),
                    ("in", self.D2, "configuration"),
                )
            ],
        )

    @pytest.mark.parametrize("shift", [15, -15], ids=["later", "earlier"])
    async def test_the_badge_day_by_day(self, world, shift):
        moved_to = self.D1 + shift * ONE
        member = await _member_with_a_user(world)
        first = await _active(world)
        since = (await dossier(world, first.id)).effective_date
        out = await _filed(world, _exit(world, self.D1, member=member))
        await _in_force(world, out, on=await _to_signed(world, out))
        await _filed(world, _entry(world, self.D2, member=member))
        told_before = len(await notifications_of(world.session, "admin_meter.active"))

        await self._corrected_exit(world, member, moved_to)
        drafted = (await _standing(world))[-1]
        corrective = (await procedures(world))[-1]  # the comeback's draft: it came back to it
        effect = await _to_signed(world, corrective, day=DAY + 10 * ONE)
        await _job(world, effect)
        badge = {}
        for day in sorted({self.D1, moved_to, self.D2}):
            await _job(world, day)
            stays = await _stays(world)
            assert {no for origin, no in stays if origin == corrective.id} == {1, 2}
            # The comeback keeps the row it had before the correction.
            badge[day] = (stays[corrective.id, 2], stays[corrective.id, 1])

        assert drafted == (
            "FAKE_CHANGE",
            ProcedureStatus.DRAFT,
            [
                ("meter_added", self.D1.isoformat()),
                ("meter_removed", moved_to.isoformat()),
                ("meter_added", self.D2.isoformat()),
            ],
        )
        assert (await _stays(world))[first.id, 1] == (
            ENDED,
            since,
            min(self.D1, moved_to) - ONE,
        )
        to_come, back = (AUTHORIZED, self.D2, None), (ACTIVE, self.D2, None)
        if shift > 0:
            over = (ENDED, self.D1, moved_to - ONE)
            wanted = {
                self.D1: ((LEAVING, self.D1, moved_to - ONE), to_come),
                moved_to: (over, to_come),
                self.D2: (over, back),
            }
        else:
            never = (WITHDRAWN, None, None)
            wanted = {
                moved_to: (never, to_come),
                self.D1: (never, to_come),
                self.D2: (never, back),
            }
        assert badge == wanted
        told = [
            n.data["effective_date"]
            for n in await notifications_of(world.session, "admin_meter.active")
        ]
        assert told[told_before:] == [self.D2.isoformat()]


# -- a pending row beside another tracked row of the meter is dated ----------------------


class TestTwoPendingRowsOfOneMeter:
    """In on D1 in force; out on D2 sent; back on D3 sent (pending). The first
    entry moved later: the corrective (its take-back and the entry on its new
    day), once sent, is pending too. Undated, the two pending rows would each
    cover every day: the core would refuse every write of the meter, in-force
    writes included, and nothing could go in force (the matrix's
    ``in-FSS-move0+``). Beside another tracked row of the meter a pending
    row is dated by its own days (``engine.timeline``)."""

    D1, D2, D3 = DAY + 60 * ONE, DAY + 90 * ONE, DAY + 120 * ONE
    D1_MOVED = D1 + 10 * ONE

    async def _all_sent(self, world: World):
        member = await _member_with_a_user(world)
        first = await _filed(world, _entry(world, self.D1, member=member))
        await _in_force(world, first, on=await _to_signed(world, first))
        out = await _filed(world, _exit(world, self.D2, member=member))
        await _send(world, out)
        await _sync(world, out.id)
        back = await _filed(world, _entry(world, self.D3, member=member, at=NOW + ONE))
        await _send(world, back)
        await _sync(world, back.id)
        beside = _state(await _row(world, EAN[0], origin=back.id))[:3]
        await _told(
            world,
            *[
                (_entry if kind == "in" else _exit)(
                    world, day, reason=reason, correction="c", member=member, at=NOW + 2 * ONE
                )
                for kind, day, reason in (
                    ("out", self.D3, TAKEN_BACK),
                    ("in", self.D2, TAKEN_BACK),
                    ("out", self.D1, TAKEN_BACK),
                    ("in", self.D1_MOVED, "configuration"),
                    ("out", self.D2, "configuration"),
                    ("in", self.D3, "configuration"),
                )
            ],
        )
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        await _sync(world, corrective.id)  # asserts the core took it
        return first, out, back, corrective, beside

    async def test_dated_while_sent_then_each_in_force_on_its_day(self, world):
        first, out, back, corrective, beside = await self._all_sent(world)
        sent = await _states(world)
        replanned = await _plan(world, out.id, back.id, corrective.id, on=DAY + ONE)

        in_force = {}
        for procedure in (out, back, corrective):
            effect = await _to_signed_from_sent(world, procedure, day=DAY + 10 * ONE)
            await _job(world, effect)
            in_force[procedure.id] = (await dossier(world, procedure.id)).status
        days = {}
        for day in (self.D1, self.D1_MOVED, self.D2, self.D3):
            await _job(world, day)
            days[day] = await _states(world)

        pending = int(RegulatoryStatus.PENDING_GRD)
        assert beside == (pending, self.D3, None)  # the first entry's row is authorised until D2
        assert sent[corrective.id] == (pending, self.D1_MOVED, self.D2 - ONE)
        assert sent[back.id] == (pending, self.D3, None)
        assert sent[first.id][0] == LEAVING
        assert replanned == []  # planning twice writes nothing
        assert set(in_force.values()) == {ProcedureStatus.IN_FORCE}
        assert days[self.D1][first.id][0] == WITHDRAWN
        assert days[self.D1_MOVED][corrective.id][0] in (ACTIVE, LEAVING)
        assert days[self.D1_MOVED][corrective.id][1:] == (self.D1_MOVED, self.D2 - ONE)
        assert days[self.D2][corrective.id] == (ENDED, self.D1_MOVED, self.D2 - ONE)
        assert days[self.D3][back.id] == (ACTIVE, self.D3, None)

    async def test_undated_again_once_the_other_row_stops_being_tracked(self, world):
        _first, out, back, corrective, _beside = await self._all_sent(world)

        back = await dossier(world, back.id)
        if back.variant == "full":
            await _answer(world, back, "review_ack")
        await _answer(world, back, "refusal")
        await _sync(world, back.id, corrective.id)
        replanned = await _plan(world, out.id, back.id, corrective.id, on=DAY + ONE)

        states = await _states(world)
        assert states[back.id][0] == int(RegulatoryStatus.REFUSED)
        assert states[corrective.id] == (int(RegulatoryStatus.PENDING_GRD), None, None)
        assert replanned == []

    async def test_the_bounds_follow_a_later_correction(self, world):
        """The exit that bounds the corrective's pending row then moved
        earlier, by another correction (its take-back and its new day in a
        third procedure, sent; the comeback announced again unchanged): the
        corrective's pending row now ends the day before the new exit. No
        write refused on the way (``_sync`` asserts it), nothing left to
        write after."""
        _first, out, back, corrective, _beside = await self._all_sent(world)
        earlier = self.D2 - 10 * ONE

        await _told(
            world,
            *[
                (_entry if kind == "in" else _exit)(
                    world, day, reason=reason, correction="c2", at=NOW + 30 * ONE
                )
                for kind, day, reason in (
                    ("out", self.D3, TAKEN_BACK),
                    ("in", self.D2, TAKEN_BACK),
                    ("out", earlier, "configuration"),
                    ("in", self.D3, "configuration"),
                )
            ],
        )
        later = (await procedures(world))[-1]
        await _send(world, later)
        await _sync(world, later.id)

        pending = int(RegulatoryStatus.PENDING_GRD)
        states = await _states(world)
        assert states[corrective.id] == (pending, self.D1_MOVED, earlier - ONE)
        assert states[back.id] == (pending, self.D3, None)
        ids = (out.id, back.id, corrective.id, later.id)
        assert await _plan(world, *ids, on=DAY + ONE) == []


async def _to_signed_from_sent(
    world: World, procedure: DossierModel, *, day: datetime.date
) -> datetime.date:
    """A procedure already sent, answered and signed on ``day``."""
    procedure = await dossier(world, procedure.id)
    if procedure.variant == "full":
        await _answer(world, procedure, "review_ack")
    await _answer(world, procedure, "approval")
    await _answer(world, procedure, "signed_return", day=day)
    effect = (await dossier(world, procedure.id)).effective_date
    assert effect is not None
    return effect
