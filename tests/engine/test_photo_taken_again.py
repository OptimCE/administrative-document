"""A photo nobody answered, and what the GRD was told since: what it still asks
once taken again (the module off then on, or a new version installed), and what
its steps come to once answered.
"""

from __future__ import annotations

import dataclasses
import datetime
import itertools
from collections.abc import Sequence
from typing import Any, ClassVar, cast

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin.service import AdminService
from engine import baseline
from engine.baseline import Choice, ask_key
from engine.photo import _unnamed
from engine.steps import PHOTO_DAY, Step, in_on, own_day, since_photo, steps_of
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.baseline_space import GONE, SINCE
from tests.engine.test_baseline_asks import _asking_plugin
from tests.engine.test_baseline_matrix import (
    _all_in_force,
    _confirmed,
    _core,
    _posted,
    _sent,
    _service,
    _signed,
    photographed,
)
from tests.engine.test_corrected_steps import MOVED
from tests.engine.test_corrections import _corrected, _job
from tests.engine.test_known_entry import known
from tests.engine.test_moves import _entry, _exit, _flagged, _in_force, _send, _sync
from tests.engine.test_refiling import _refile
from tests.engine.test_tidying import TAKEN_BACK, _lapse, _refuse
from tests.engine.test_tidying import _service as _procedures
from tests.engine.test_tidying import _told as _told_core
from tests.engine.test_unanswered_baseline import (
    AFTER,
    BEFORE,
    DAY,
    HOUR,
    LATER,
    _asked,
    _choice,
    _confirm,
    _installed,
    _lines,
    _off_and_on,
    _periods,
)
from tests.engine.world import (
    EAN,
    NOW,
    World,
    active_changes,
    add_key,
    add_meter,
    asked,
    changes,
    dossier,
    event,
    make_world,
    procedures,
    route,
    set_subscription,
)

D = datetime.date
TODAY = NOW.date()

AGAIN = pytest.mark.parametrize("again", [_off_and_on, _installed], ids=["off and on", "installed"])


def _on(world: World, at: datetime.datetime) -> AdminService:
    """The product's use cases at that moment."""
    service = _service(world)
    service._now = lambda: at  # type: ignore[method-assign]
    return service


async def _rows_of(world: World, ref: str) -> list[int]:
    rows = await world.session.execute(
        text(
            "SELECT regulatory_status FROM regulatory_link_status "
            "WHERE id_community = :c AND subject_ref = :r ORDER BY id"
        ),
        {"c": world.id_community, "r": ref},
    )
    return [row[0] for row in rows]


async def _photographed(world: World) -> dict[str, str]:
    return _asked(await _service(world).baseline(world.id_community))


async def _planned_out(world: World, *, day: D = LATER, sent: bool = False) -> None:
    """An exit of the second meter, in the CRM, and in a draft or with the GRD."""
    await _left_on(world, day, EAN[1])
    out = await route(world, _exit(world, day, ean=EAN[1], at=BEFORE))
    if sent:
        await _send(world, await dossier(world, out.dossiers[0]))
    await _sync(world, *out.dossiers)
    assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.LEAVING]


async def _off_and_on_again(world: World) -> None:
    """After ``_off_and_on``."""
    await set_subscription(world, active=False, at=NOW - HOUR / 2)
    await route(world, _entry(world, LATER, ean=EAN[3], at=NOW - HOUR / 2))
    await set_subscription(world, active=True, at=NOW - HOUR / 4)


async def _left_on(world: World, day: D | None, ean: str) -> None:
    """The CRM's record of the meter ends: ``day`` is its first day out. None:
    it has no end."""
    await world.session.execute(
        text("UPDATE meter_data SET end_date = :d WHERE ean = :e"),
        {"d": day and day - DAY, "e": ean},
    )


@AGAIN
class TestWhatIsInForceSinceIsNotAskedAbout:
    """The GRD has it: asked again, its answer would be written over it, or
    would tell it twice."""

    @pytest.mark.parametrize("how", ["authorised", "in force"])
    async def test_a_meter(self, db_session, again, how):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await add_meter(world, EAN[1], start=D(2026, 10, 1))
        if how == "authorised":
            done = await route(world, known(world, EAN[1], D(2026, 10, 1), at=BEFORE))
            await _sync(world, *done.dossiers)
        else:
            await route(world, _entry(world, D(2026, 10, 1), ean=EAN[1], at=BEFORE))
            await _posted(world, in_force=True)
        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.ACTIVE]
        await again(world)

        assert await _photographed(world) == {EAN[0]: "present"}
        await _confirm(world)

        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.ACTIVE]
        assert await _lines(world, EAN[1]) == []

    async def test_a_meter_that_left_since_and_came_back_unseen_is(self, db_session, again):
        """Its exit is in force: the GRD has it out, where the CRM has it in."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await route(world, _entry(world, D(2026, 10, 1), ean=EAN[1], at=BEFORE))
        await _posted(world, in_force=True)
        await route(world, _exit(world, TODAY, ean=EAN[1], at=BEFORE))
        await _posted(world, in_force=True)
        await add_meter(world, EAN[1], start=TODAY)
        await again(world)

        assert await _photographed(world) == {EAN[0]: "present", EAN[1]: "present"}
        await _confirm(world, _choice(world, EAN[1], Choice.NOT_NOTIFIED))

        assert await _lines(world, EAN[1]) == [("meter_added", None)]
        assert (await _rows_of(world, EAN[1]))[-1] == RegulatoryStatus.TO_NOTIFY

    @pytest.mark.parametrize("sent", [False, True])
    async def test_a_meter_whose_exit_is_planned(self, db_session, again, sent):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await add_meter(world, EAN[1], start=D(2026, 10, 1))
        await route(world, _entry(world, D(2026, 10, 1), ean=EAN[1], at=BEFORE))
        await _posted(world, in_force=True)
        await _planned_out(world, sent=sent)
        await again(world)

        assert await _photographed(world) == {EAN[0]: "present"}

    async def test_a_key(self, db_session, again):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        key = await add_key(world, start=D(2026, 10, 1))
        assigned = event(
            world,
            "operation.key_assigned",
            payload={
                "id_sharing_operation": world.operation,
                "id_key": key,
                "effective_date": "2026-10-01",
            },
            aggregate=("operation", str(world.operation)),
            at=BEFORE,
        )
        assert (await route(world, assigned)).outcome == EventOutcome.ROUTED
        await _posted(world, in_force=True)
        assert await _rows_of(world, str(key)) == [RegulatoryStatus.ACTIVE]
        await again(world)

        view = await _service(world).baseline(world.id_community)
        assert _asked(view, of="key") == {}
        await _confirm(world)

        assert await _rows_of(world, str(key)) == [RegulatoryStatus.ACTIVE]

    async def test_a_request(self, db_session, tmp_path, again):
        world = await make_world(db_session, plugin=_asking_plugin(tmp_path))
        await add_meter(world, EAN[0])
        await _photographed(world)
        new = await create_sharing_operation(db_session, id_community=world.id_community, name="B")
        created = event(
            world,
            "operation.created",
            payload={"id_sharing_operation": new, "type": 2},
            aggregate=("operation", str(new)),
            at=BEFORE,
        )
        assert (await route(world, created)).outcome == EventOutcome.ROUTED
        (request,) = [p for p in await procedures(world) if p.id_sharing_operation == new]
        await _sent(world, request)
        await _confirmed(world, request, on=TODAY)
        await again(world)

        view = await _service(world).baseline(world.id_community)

        keys = [item["key"] for item in view["items"]]
        assert ask_key("FAKE_OPENING", world.operation) in keys
        assert ask_key("FAKE_OPENING", new) not in keys


class TestAMeterInForceThatIsToLeave:
    """Its starting state was answered; the module goes off, then on."""

    async def _answered(self, world: World) -> None:
        await add_meter(world, EAN[1], start=SINCE)
        await _photographed(world)
        await _confirm(world, _choice(world, EAN[1], Choice.ACTIVE))

    @pytest.mark.parametrize("sent", [False, True])
    async def test_is_not_asked_about(self, db_session, sent):
        world = await make_world(db_session)
        await self._answered(world)
        await _planned_out(world, sent=sent)
        await _off_and_on(world)

        assert await _photographed(world) == {}
        again = await route(world, _exit(world, LATER, ean=EAN[1], at=NOW - HOUR / 8))

        assert again.outcome == EventOutcome.ALREADY_REFLECTED
        assert await _lines(world, EAN[1]) == ([] if sent else [("meter_removed", str(LATER))])

    async def test_nor_is_it_when_the_core_put_that_exit_earlier(self, db_session):
        """Its first day out as the core announced it first counts no more."""
        world = await make_world(db_session)
        await self._answered(world)
        await _planned_out(world, day=AFTER)
        for step, day, reason in ((_entry, AFTER, TAKEN_BACK), (_exit, LATER, MOVED)):
            said = step(world, day, ean=EAN[1], reason=reason, correction="c", at=BEFORE)
            await _told_core(world, said)
        await _left_on(world, LATER, EAN[1])
        await _off_and_on(world)

        assert await _photographed(world) == {}

    @pytest.mark.parametrize("now", [None, LATER + 9 * DAY], ids=["deleted", "moved"])
    @pytest.mark.parametrize("sent", [False, True])
    async def test_nor_when_the_crm_no_longer_has_that_exit(self, db_session, sent, now):
        """Taken back, or moved, while the module was off: the annexe files what
        the CRM would have said had the module been on (``engine.reconcile``),
        and asks nothing. Its next exit is filed."""
        world = await make_world(db_session)
        await self._answered(world)
        await _planned_out(world, sent=sent)
        await _left_on(world, now, EAN[1])
        await _off_and_on(world)

        assert await _photographed(world) == {}
        back = [("meter_added", str(LATER))] if sent else []
        moved = [] if now is None else [("meter_removed", str(now))]
        assert await _lines(world, EAN[1]) == back + moved
        out = LATER + 20 * DAY
        await _left_on(world, out, EAN[1])
        result = await route(world, _exit(world, out, ean=EAN[1], at=NOW - HOUR / 8))

        assert result.outcome == EventOutcome.ROUTED
        assert await _lines(world, EAN[1]) == [*back, ("meter_removed", str(out))]

    @pytest.mark.parametrize("sent", [False, True])
    async def test_out_since_and_back_unseen_it_is(self, db_session, sent):
        world = await make_world(db_session)
        await self._answered(world)
        left = TODAY - 5 * DAY
        await _planned_out(world, day=left, sent=sent)
        await add_meter(world, EAN[1], start=TODAY)
        await _off_and_on(world)

        assert await _photographed(world) == {EAN[1]: "added"}
        # That exit is over: told with the entry, in force the same day, it
        # comes before it.
        await _confirm(world, _choice(world, EAN[1], Choice.NOT_NOTIFIED))
        await _posted(world, in_force=True)

        assert RegulatoryStatus.ACTIVE in await _rows_of(world, EAN[1])


class TestAMeterInForceSinceTheFirstPhotoThatLeftUnseen:
    """The module was off: the GRD has it, where the CRM has it out."""

    async def _gone(self, world: World) -> None:
        await add_meter(world, EAN[0])
        await _photographed(world)
        await add_meter(world, EAN[1], start=D(2026, 10, 1))
        await route(world, _entry(world, D(2026, 10, 1), ean=EAN[1], at=BEFORE))
        await _posted(world, in_force=True)
        await _left_on(world, TODAY - DAY, EAN[1])

    @AGAIN
    async def test_is_asked_about(self, db_session, again):
        world = await make_world(db_session)
        await self._gone(world)
        await again(world)

        assert await _photographed(world) == {EAN[0]: "present", EAN[1]: "removed"}
        await _confirm(world, _choice(world, EAN[1], Choice.NOT_NOTIFIED))

        assert [kind for kind, _day in await _lines(world, EAN[1])] == ["meter_removed"]
        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.LEAVING]

    async def test_one_the_grd_has_not_agreed_to_is_not(self, db_session):
        """Sent, no more: its procedure says what became of it."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await add_meter(world, EAN[1], start=D(2026, 10, 1))
        await route(world, _entry(world, D(2026, 10, 1), ean=EAN[1], at=BEFORE))
        await _posted(world, in_force=False)
        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.PENDING_GRD]
        await _left_on(world, TODAY - DAY, EAN[1])
        await _off_and_on(world)

        assert await _photographed(world) == {EAN[0]: "present"}

    async def test_is_asked_about_until_answered(self, db_session):
        world = await make_world(db_session)
        await self._gone(world)
        await _off_and_on(world)
        await _photographed(world)
        await set_subscription(world, active=False, at=NOW - HOUR / 2)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW - HOUR / 2))
        await set_subscription(world, active=True, at=NOW - HOUR / 4)

        assert await _photographed(world) == {EAN[0]: "present", EAN[1]: "removed"}
        await _confirm(world, _choice(world, EAN[1], Choice.ENDED))

        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.ENDED]

    async def test_back_unseen_it_is_asked_about_no_more(self, db_session):
        """The GRD has it, and the CRM again."""
        world = await make_world(db_session)
        await self._gone(world)
        await _off_and_on(world)
        assert await _photographed(world) == {EAN[0]: "present", EAN[1]: "removed"}
        await set_subscription(world, active=False, at=NOW - HOUR / 2)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW - HOUR / 2))
        await add_meter(world, EAN[1], start=TODAY)
        await set_subscription(world, active=True, at=NOW - HOUR / 4)

        assert await _photographed(world) == {EAN[0]: "present"}
        await _confirm(world)

        assert await _lines(world, EAN[1]) == []
        assert await _rows_of(world, EAN[1]) == [RegulatoryStatus.ACTIVE]

    @AGAIN
    async def test_one_asked_about_already_is_asked_once(self, db_session, again):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _photographed(world)
        for step in (_exit(world, TODAY - 9 * DAY), _entry(world, TODAY - 5 * DAY)):
            await route(world, dataclasses.replace(step, occurred_at=BEFORE))
            await _posted(world, in_force=True)
        await _left_on(world, TODAY - DAY, EAN[0])
        await again(world)

        assert await _photographed(world) == {EAN[0]: "present"}


class TestTheComebackOfAMeterFoundGone:
    """Told before the answer as after it, whatever the CRM still says of the
    day the meter left."""

    @pytest.mark.parametrize("before", [None, D(2024, 12, 31)], ids=["no record", "an older one"])
    @pytest.mark.parametrize("answer", [Choice.ENDED, Choice.NOT_NOTIFIED])
    @pytest.mark.parametrize("order", ["answered first", "comeback first"])
    async def test_its_record_deleted(self, db_session, before, answer, order):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))
        await set_subscription(world, active=False, at=NOW - 2 * HOUR)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW - 2 * HOUR))
        await db_session.execute(text("DELETE FROM meter_data WHERE ean = :e"), {"e": EAN[0]})
        if before is not None:
            await add_meter(world, EAN[0], start=before - 30 * DAY, end=before)
        await set_subscription(world, active=True, at=NOW - HOUR)
        assert await _photographed(world) == {EAN[0]: "removed"}
        (question,) = await asked(world)
        assert question.payload_json[PHOTO_DAY] == (
            None if before is None else (before + DAY).isoformat()
        )

        if order == "answered first":
            await _confirm(world, _choice(world, EAN[0], answer))
        back = await route(world, _entry(world, LATER))
        if order == "comeback first":
            await _confirm(world, _choice(world, EAN[0], answer))

        assert back.outcome == EventOutcome.ROUTED
        exit_ = [("meter_removed", None)] if answer == Choice.NOT_NOTIFIED else []
        assert await _lines(world) == [*exit_, ("meter_added", LATER.isoformat())]


class TestAnOlderPhotoWhoseStepsWereLost:
    async def test_they_are_written_again(self, db_session):
        """This version was put back to the one before, which deletes the steps,
        then installed again: an exit planned meanwhile follows the entry."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await _left_on(world, LATER, EAN[0])
        await route(world, _exit(world, LATER))
        for question in await asked(world):
            await db_session.delete(question)
        await db_session.flush()

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_added", None), ("meter_removed", LATER.isoformat())]


@pytest.mark.parametrize("left", ["two steps", "one step", "put back"])
class TestACorrectionFiledBeforeTheInstallation:
    """The first day the photo found, corrected before this version came: the
    one before filed it without knowing which step it takes back. It kept both
    halves; the one released kept the take-back alone, the new day passing for
    known already. ``put back``: filed by this version, replaced for a while."""

    MOVED_TO = SINCE + 5 * DAY

    async def _corrected(self, world: World, left: str, *steps: tuple, cut: bool = False) -> None:
        """``cut``: the module goes off and on once this version is there."""
        await add_meter(world, EAN[0], start=SINCE)
        await _photographed(world)
        await _told_core(world, *_corrected(world, "c", ("out", SINCE, TAKEN_BACK), *steps))
        record = "DELETE FROM meter_data WHERE ean = :e"
        if steps:
            record = "UPDATE meter_data SET start_date = :d WHERE ean = :e"
        await world.session.execute(text(record), {"e": EAN[0], "d": self.MOVED_TO})
        await _installed(world, back=left == "put back")
        if left == "one step":
            for change in await changes(world):
                if change.kind == "meter_added":
                    await world.session.delete(change)
            await world.session.flush()
        if cut:
            await _off_and_on(world)

    @pytest.mark.parametrize("cut", [False, True])
    @pytest.mark.parametrize("answer", [Choice.ACTIVE, Choice.IN_PROGRESS, Choice.NOT_NOTIFIED])
    async def test_moved(self, db_session, left, answer, cut):
        world = await make_world(db_session)
        await self._corrected(world, left, ("in", self.MOVED_TO, MOVED), cut=cut)
        await _photographed(world)
        (question,) = await asked(world)
        assert own_day(question) == str(SINCE)  # the day that take-back names

        sent = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent))

        new_day = [("meter_added", str(self.MOVED_TO))]
        had = answer != Choice.NOT_NOTIFIED
        assert await _lines(world) == [("meter_removed", str(SINCE))] * had + new_day
        # The badge the version before gave the new day, and that of the first.
        first = RegulatoryStatus.LEAVING if had else RegulatoryStatus.WITHDRAWN
        assert await _rows_of(world, EAN[0]) == [RegulatoryStatus.TO_NOTIFY, first]
        *_, entry = [c for c in await changes(world) if own_day(c) == str(self.MOVED_TO)]
        assert entry.payload_json["correction_id"] == "c"

    @pytest.mark.parametrize("cut", [False, True])
    async def test_moved_and_told_it_is_told_no_more(self, db_session, left, cut):
        """The GRD has both halves already, or the take-back alone."""
        world = await make_world(db_session)
        await self._corrected(world, left, ("in", self.MOVED_TO, MOVED))
        for procedure in await procedures(world):
            if procedure.status == ProcedureStatus.DRAFT:
                await _send(world, procedure)
        if cut:
            await _off_and_on(world)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        new_day = [("meter_added", str(self.MOVED_TO))]
        assert await _lines(world) == (new_day if left == "one step" else [])

    @pytest.mark.parametrize("answer", [Choice.ACTIVE, Choice.IN_PROGRESS, Choice.NOT_NOTIFIED])
    async def test_deleted(self, db_session, left, answer):
        world = await make_world(db_session)
        await self._corrected(world, left)

        sent = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent))

        had = answer != Choice.NOT_NOTIFIED
        assert await _lines(world) == [("meter_removed", str(SINCE))] * had


class TestTheTakeBackAnOlderVersionDidNotName:
    """``photo._unnamed``: what it goes by, one thing at a time."""

    MATCHES: ClassVar[dict[str, Any]] = {
        "kind": "meter_removed",
        "day": SINCE,
        "said": NOW,
        "reason": TAKEN_BACK,
        "takes_back": None,
        "status": ChangeStatus.ATTACHED,
    }

    def _found(self, *beside: Step, **but: object) -> bool:
        of: dict[str, Any] = {**self.MATCHES, **but}
        payload = {"effective_date": str(of["day"]), "reason": of["reason"]}
        if of["takes_back"] is not None:
            payload["takes_back"] = str(of["takes_back"])
        change = ChangeModel(
            id=7,
            kind=of["kind"],
            detected_at=of["said"],
            status=int(of["status"]),
            payload_json=payload,
        )
        steps = [*beside, Step(change, int(ProcedureStatus.DRAFT))]
        return _unnamed("meter_added", steps, since=BEFORE, until=str(TODAY)) is steps[-1]

    def _entry(self, day: D) -> Step:
        payload = {"effective_date": str(day)}
        entry = ChangeModel(
            id=3,
            kind="meter_added",
            detected_at=NOW,
            status=int(ChangeStatus.ATTACHED),
            payload_json=payload,
        )
        return Step(entry, int(ProcedureStatus.DRAFT))

    def test_it_is_that_one(self):
        assert self._found()
        assert self._found(self._entry(SINCE + DAY))
        assert self._found(self._entry(SINCE + DAY), takes_back=99)  # a step that is gone

    @pytest.mark.parametrize(
        "but",
        [
            {"kind": "meter_added"},
            {"day": TODAY + DAY},
            {"said": BEFORE - HOUR},
            {"reason": None},
            {"status": ChangeStatus.CANCELLED},
        ],
        ids=lambda but: next(iter(but)),
    )
    def test_it_is_not(self, but):
        assert not self._found(**but)

    def test_nor_one_that_takes_back_a_step_filed(self):
        assert not self._found(self._entry(SINCE + DAY), takes_back=3)

    def test_nor_one_whose_step_is_filed_again(self):
        assert not self._found(self._entry(SINCE))


class TestAMeterFoundGoneByAnOlderPhoto:
    @pytest.mark.parametrize("left", ["two steps", "one step", "put back"])
    @pytest.mark.parametrize("answer", [Choice.ENDED, Choice.IN_PROGRESS, Choice.NOT_NOTIFIED])
    async def test_its_last_day_corrected_before(self, db_session, tmp_path, answer, left):
        """The version released kept the new day alone, and not what it moves: a
        GRD nobody told yet hears of the exit twice, first with no day (known
        limit)."""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        moved = GONE + 5 * DAY
        await _told_core(
            world, *_corrected(world, "c", ("in", GONE, TAKEN_BACK), ("out", moved, MOVED))
        )
        await _left_on(world, moved, EAN[0])
        await _installed(world, back=left == "put back")
        if left == "one step":
            for change in await changes(world):
                if change.kind == "meter_added":
                    await world.session.delete(change)
            await world.session.flush()

        sent = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent))

        told = answer != Choice.NOT_NOTIFIED
        new_day = [("meter_removed", str(moved))]
        if left == "one step":
            assert await _lines(world) == [("meter_removed", None)] * (not told) + new_day
        else:
            assert await _lines(world) == [("meter_added", str(GONE))] * told + new_day

    @pytest.mark.parametrize("answer", [Choice.ENDED, Choice.IN_PROGRESS, Choice.NOT_NOTIFIED])
    async def test_leaves_again_after_its_comeback(self, db_session, tmp_path, answer):
        """The comeback was sent, and has begun, before this version came."""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        comeback = TODAY - 3 * DAY
        (sent,) = (await route(world, _entry(world, comeback))).dossiers
        await _send(world, await dossier(world, sent))
        await add_meter(world, EAN[0], start=comeback)
        await _installed(world)
        on = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=on))

        assert (await route(world, _exit(world, LATER))).outcome == EventOutcome.ROUTED

        assert (await _lines(world))[-1] == ("meter_removed", str(LATER))


class TestWhatWasFiledBeforeTheQuestion:
    """In a period before: it says nothing of what became of the question."""

    BACK = TODAY - 20 * DAY

    async def _back_unseen(self, world: World) -> None:
        """In, then out, all of it in force; back while the module was off."""
        await add_meter(world, EAN[0], start=SINCE)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))
        await route(world, _exit(world, D(2026, 10, 1), at=BEFORE))
        await _posted(world, in_force=True)
        for change in await changes(world):
            change.detected_at = BEFORE
        await _left_on(world, D(2026, 10, 1), EAN[0])
        await add_meter(world, EAN[0], start=self.BACK)
        await _off_and_on(world)
        assert await _photographed(world) == {EAN[0]: "added"}

    @pytest.mark.parametrize("older", [False, True])
    async def test_gone_unseen_it_is_asked_about_no_more(self, db_session, older):
        world = await make_world(db_session)
        await self._back_unseen(world)
        if older:
            await _installed(world)
        await world.session.execute(
            text("DELETE FROM meter_data WHERE start_date = :d"), {"d": self.BACK}
        )
        await _off_and_on_again(world)

        assert await _photographed(world) == {}

    async def test_the_answer_goes_by_the_day_the_crm_has_now(self, db_session):
        """Put right twice: said by the core, then unseen."""
        world = await make_world(db_session)
        await self._back_unseen(world)
        said, now_on = self.BACK - 5 * DAY, self.BACK + 5 * DAY
        await route(world, known(world, day=said, correction="k", previous=self.BACK))
        await world.session.execute(
            text("UPDATE meter_data SET start_date = :n WHERE start_date = :d"),
            {"n": now_on, "d": self.BACK},
        )
        await _off_and_on_again(world)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=now_on))

        rows = await world.session.execute(
            text("SELECT valid_from FROM regulatory_link_status ORDER BY id")
        )
        assert [row[0] for row in rows] == [SINCE, now_on]


@pytest.mark.parametrize("sent", [False, True])
class TestAComebackPlannedBeforeTheQuestionWasAskedAgain:
    """Nobody answered the first photo. The meter left since and is to come back:
    both filed. The module off, the CRM has it back earlier, or never out."""

    async def _asked_again(
        self, world: World, sent: bool, *, back: D | None, then: Sequence[tuple[Any, D]] = ()
    ) -> None:
        """``then``: what is planned after that comeback, by turns an exit and
        an entry; the CRM has it all."""
        await add_meter(world, EAN[0])
        await _photographed(world)
        out = await route(world, _exit(world, GONE, at=BEFORE))
        if sent:
            await _send(world, await dossier(world, out.dossiers[0]))
        await route(world, _entry(world, LATER, at=BEFORE))
        for step, day in then:
            await route(world, step(world, day, at=BEFORE))
        if back is not None:
            await _left_on(world, GONE, EAN[0])
            days = [back, *(day for _, day in then)]
            for start, end in itertools.zip_longest(days[::2], days[1::2]):
                await add_meter(world, EAN[0], start=start, end=end and end - DAY)
        await _off_and_on(world)
        assert await _photographed(world) == {EAN[0]: "present"}

    async def test_once_the_meter_is_back_it_tells_nothing(self, db_session, sent):
        """The GRD has it, says the manager: neither its exit nor that day is
        to be told."""
        world = await make_world(db_session)
        await self._asked_again(world, sent, back=TODAY - 5 * DAY)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        assert await _lines(world) == []

    async def test_it_is_told_after_the_entry(self, db_session, sent):
        world = await make_world(db_session)
        await self._asked_again(world, sent, back=None)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        exit_ = [] if sent else [("meter_removed", GONE.isoformat())]
        entries = [("meter_added", None), ("meter_added", LATER.isoformat())]
        assert await _lines(world) == [*exit_, *entries]

    async def test_so_is_each_exit_the_crm_has(self, db_session, sent):
        """Not only the next one: it is to leave twice."""
        world = await make_world(db_session)
        steps = [(_exit, AFTER), (_entry, AFTER + 30 * DAY), (_exit, AFTER + 60 * DAY)]
        await self._asked_again(world, sent, back=TODAY - 5 * DAY, then=steps)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        assert [day for _kind, day in await _lines(world)] == [d.isoformat() for _, d in steps]


class TestTheAnswerProposedForAMeterTheCrmHas:
    """Nobody answered the first photo, and the module goes off, then on. « In
    force » is proposed, unless by what the GRD received the meter is out that
    day: confirmed unread, it would keep it out."""

    EARLY = TODAY - 5 * DAY

    async def _proposed(
        self, world: World, *told: tuple[Any, D, str], back: D | None = None, status: int = 1
    ) -> str:
        """``told``: its steps since that photo, and what became of each.
        ``back``: the CRM had it out from ``GONE`` until then; None: never out."""
        await add_meter(world, EAN[0], status=status)
        await _photographed(world)
        for step, day, fate in told:
            filed = await route(world, step(world, day, at=BEFORE))
            holder = await dossier(world, filed.dossiers[0])
            if fate == "refused":  # only a procedure that adds a meter can be
                await route(world, _entry(world, LATER, ean=EAN[1], at=BEFORE))
            if fate != "draft":
                await _send(world, holder)
            if fate == "refused":
                await _refuse(world, holder)
            if fate == "lapsed":
                await _lapse(world, holder)
            if fate == "in force":
                await _signed(world, holder, day=GONE)
                await _in_force(world, holder, on=TODAY)
            if fate == "no day":
                (line,) = await active_changes(world, holder.id)
                line.payload_json = {**line.payload_json, "effective_date": None}
        if back is not None:
            await _left_on(world, GONE, EAN[0])
            await add_meter(world, EAN[0], start=back)
        await _off_and_on(world)
        (item,) = (await _service(world).baseline(world.id_community))["items"]
        assert item["change"] == "present"
        return str(item["default_choice"])

    @pytest.mark.parametrize("back", [EARLY, None], ids=["back early", "never out"])
    @pytest.mark.parametrize("comeback", [None, "draft", "sent"])
    async def test_told_out_it_is_to_be_notified(self, db_session, comeback, back):
        """Its comeback planned for a later day, or none: that day, it is out."""
        world = await make_world(db_session)
        told = [(_exit, GONE, "sent"), (_entry, LATER, comeback)][: 2 if comeback else 1]

        assert await self._proposed(world, *told, back=back) == Choice.NOT_NOTIFIED

    @pytest.mark.parametrize("fate", ["no day", "in force"])
    async def test_told_out_with_no_day_or_in_force_too(self, db_session, fate):
        world = await make_world(db_session)

        proposed = await self._proposed(world, (_exit, GONE, fate), back=self.EARLY)

        assert proposed == Choice.NOT_NOTIFIED

    @pytest.mark.parametrize("leaves", [False, True])
    async def test_confirmed_unread_its_entry_is_told(self, db_session, leaves):
        world = await make_world(db_session)
        await self._proposed(
            world, (_exit, GONE, "sent"), (_entry, LATER, "draft"), back=self.EARLY
        )

        await _confirm(world)
        if leaves:
            await route(world, _exit(world, AFTER, at=NOW - HOUR / 8))

        next_ = [("meter_removed", AFTER.isoformat())] if leaves else []
        assert await _lines(world) == [("meter_added", None), *next_]

    @pytest.mark.parametrize(
        "told",
        [
            [],
            [(_exit, GONE, "draft")],
            [(_exit, GONE, "draft"), (_entry, LATER, "draft")],
            [(_exit, LATER, "sent")],
            [(_exit, GONE, "sent"), (_entry, EARLY, "sent")],
            [(_exit, GONE, "refused")],
            [(_exit, GONE, "lapsed")],
        ],
        ids=["nothing", "draft", "drafts", "to come", "back", "refused", "lapsed"],
    )
    async def test_otherwise_it_is_in_force(self, db_session, told):
        world = await make_world(db_session)
        back = None if told in ([], [(_exit, LATER, "sent")]) else self.EARLY

        assert await self._proposed(world, *told, back=back) == Choice.ACTIVE

    async def test_one_the_crm_has_waiting_is_to_be_notified_as_before(self, db_session):
        world = await make_world(db_session)

        assert await self._proposed(world, status=3) == Choice.NOT_NOTIFIED

    @pytest.mark.parametrize("comeback", ["draft", "sent"])
    async def test_its_comeback_filed_already_it_is_in_force(self, db_session, comeback):
        """The question is still about the stay before that exit: its entry told
        too, the GRD would hear of two."""
        world = await make_world(db_session)
        told = [(_exit, GONE, "sent"), (_entry, self.EARLY, comeback)]
        assert await self._proposed(world, *told, back=self.EARLY) == Choice.ACTIVE

        await _confirm(world)

        waiting = [("meter_added", self.EARLY.isoformat())] if comeback == "draft" else []
        assert await _lines(world) == waiting


class TestTheAnswerProposedOnceTheGrdKnowsMore:
    """What was proposed goes by what the GRD has when it is read, not when the
    photo was taken again: a draft is sent, or lapses, before the answer."""

    EARLY = TODAY - 5 * DAY
    _proposed = TestTheAnswerProposedForAMeterTheCrmHas._proposed

    async def _now(self, world: World, *, on: D = TODAY) -> str:
        at = NOW + (on - TODAY)
        view = await _on(world, at).baseline(world.id_community)
        (item,) = view["items"]
        return str(item["default_choice"])

    async def _holder(self, world: World, day: D) -> DossierModel:
        """The procedure the step of ``day`` was filed in last."""
        steps = await steps_of(world.session, world.id_community, world.operation, EAN[0])
        (*_, last) = [s for s in steps if s.day == day.isoformat() and not s.asked]
        assert last.change.id_dossier is not None
        return await dossier(world, last.change.id_dossier)

    @pytest.mark.parametrize("comeback", [False, True])
    async def test_its_exit_sent_since_it_is_to_be_notified(self, db_session, comeback):
        world = await make_world(db_session)
        told = [(_exit, GONE, "draft"), (_entry, LATER, "draft")][: 1 + comeback]
        assert await self._proposed(world, *told, back=self.EARLY) == Choice.ACTIVE

        await _send(world, await self._holder(world, GONE))

        assert await self._now(world) == Choice.NOT_NOTIFIED

    async def test_confirmed_unread_its_entry_is_told(self, db_session):
        """With no answer of its own, a line is what is proposed that moment."""
        world = await make_world(db_session)
        await self._proposed(world, (_exit, GONE, "draft"), back=self.EARLY)
        await _send(world, await self._holder(world, GONE))

        await _confirm(world)

        assert await _lines(world) == [("meter_added", None)]
        (item,) = (await _service(world).baseline(world.id_community))["items"]
        assert item["chosen"] == Choice.NOT_NOTIFIED

    async def test_the_manager_s_own_answer_stands(self, db_session):
        world = await make_world(db_session)
        await self._proposed(world, (_exit, GONE, "draft"), back=self.EARLY)
        await _send(world, await self._holder(world, GONE))

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        assert await _lines(world) == []

    async def test_its_exit_lapsed_since_it_is_in_force(self, db_session):
        world = await make_world(db_session)
        proposed = await self._proposed(world, (_exit, GONE, "sent"), back=self.EARLY)
        assert proposed == Choice.NOT_NOTIFIED

        await _lapse(world, await self._holder(world, GONE))

        assert await self._now(world) == Choice.ACTIVE
        await _confirm(world)
        assert await _lines(world) == []

    async def test_that_exit_filed_again_and_sent_it_is_to_be_notified(self, db_session):
        world = await make_world(db_session)
        proposed = await self._proposed(world, (_exit, GONE, "lapsed"), back=self.EARLY)
        assert proposed == Choice.ACTIVE

        await _refile(world, await self._holder(world, GONE))
        await _send(world, await self._holder(world, GONE))

        assert await self._now(world) == Choice.NOT_NOTIFIED

    async def test_that_exit_moved_in_the_crm_and_sent_too(self, db_session):
        """Said again after the photo, on a day that still comes before what it
        found."""
        world = await make_world(db_session)
        await self._proposed(world, (_exit, GONE, "draft"), back=self.EARLY)

        said = {"correction": "c", "at": NOW - HOUR / 4}
        await route(world, _exit(world, self.EARLY, reason=TAKEN_BACK, **said))
        await route(world, _entry(world, GONE, reason=TAKEN_BACK, **said))
        await route(world, _exit(world, GONE + DAY, **said))
        await route(world, _entry(world, self.EARLY, **said))
        await _send(world, await self._holder(world, GONE + DAY))

        assert await self._now(world) == Choice.NOT_NOTIFIED
        await _confirm(world)
        assert await _lines(world) == [("meter_added", self.EARLY.isoformat())]

    @pytest.mark.parametrize("dated", [True, False])
    async def test_an_exit_said_after_the_photo_changes_nothing(self, db_session, dated):
        """It ends the stay the question is about: the GRD had the meter."""
        world = await make_world(db_session)
        assert await self._proposed(world) == Choice.ACTIVE

        await route(world, _exit(world, self.EARLY, at=NOW - HOUR / 4))
        holder = await self._holder(world, self.EARLY)
        await _send(world, holder)
        if not dated:  # as an older core says it
            (line,) = await active_changes(world, holder.id)
            line.payload_json = {**line.payload_json, "effective_date": None}
            await db_session.flush()

        assert await self._now(world) == Choice.ACTIVE

    @pytest.mark.parametrize("said", ["before", "after"])
    async def test_an_exit_on_the_first_day_of_the_stay(self, db_session, said):
        """Said before the question, the meter came back that very day; after
        it, it ends the stay on the day it began."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=self.EARLY)
        await _photographed(world)
        if said == "before":
            await route(world, _exit(world, self.EARLY, at=BEFORE))
        await _off_and_on(world)
        await _photographed(world)
        if said == "after":
            await route(world, _exit(world, self.EARLY, at=NOW - HOUR / 4))
        await _send(world, await self._holder(world, self.EARLY))

        out = said == "before"
        assert await self._now(world) == (Choice.NOT_NOTIFIED if out else Choice.ACTIVE)

    async def test_nor_does_one_to_come_once_its_day_has_come(self, db_session):
        world = await make_world(db_session)
        assert await self._proposed(world, (_exit, LATER, "sent")) == Choice.ACTIVE

        assert await self._now(world, on=LATER + DAY) == Choice.ACTIVE

    async def test_its_comeback_begun_since_it_is_in_force(self, db_session):
        world = await make_world(db_session)
        told = [(_exit, GONE, "sent"), (_entry, LATER, "sent")]
        assert await self._proposed(world, *told, back=self.EARLY) == Choice.NOT_NOTIFIED

        assert await self._now(world, on=LATER) == Choice.ACTIVE

    async def test_with_no_question_to_go_by_nothing_changes(self, db_session):
        """Each view writes the one that is missing; were it not, the page would
        still have to open, for every meter of the community."""
        world = await make_world(db_session)
        await self._proposed(world, (_exit, GONE, "sent"), back=self.EARLY)
        await db_session.execute(
            update(ChangeModel)
            .where(ChangeModel.status == int(ChangeStatus.PENDING))
            .values(status=int(ChangeStatus.CANCELLED))
        )
        period = (await _periods(world))[-1]

        proposed = await baseline.as_proposed(db_session, period, now=NOW)

        assert proposed == period.baseline_json

    async def test_only_the_meters_something_was_filed_about_are_read(
        self, db_session, monkeypatch
    ):
        """One query for each: a community has hundreds, and opens this page."""
        world = await make_world(db_session)
        await add_meter(world, EAN[1])
        await add_meter(world, EAN[0])
        await _photographed(world)
        (out,) = (await route(world, _exit(world, GONE, at=BEFORE))).dossiers
        await _send(world, await dossier(world, out))
        await _off_and_on(world)
        await _photographed(world)
        read = []

        async def spied(local: Any, community: int, operation: int, ean: str) -> list[Step]:
            read.append(ean)
            return await steps_of(local, community, operation, ean)

        monkeypatch.setattr(baseline, "steps_of", spied)
        assert await _photographed(world) == {EAN[0]: "present", EAN[1]: "present"}
        assert read == [EAN[0]]

    async def test_a_photo_taken_once_is_read_as_it_is(self, db_session):
        """Nothing is asked of the database."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        (period,) = await _periods(world)

        proposed = await baseline.as_proposed(cast(AsyncSession, None), period, now=NOW)

        assert proposed == period.baseline_json


class TestInForceSaidOfAMeterThatIsBack:
    """The GRD was told the exit of a meter; the CRM has it again once the
    module is back on. « In force » says it of the comeback, from its own day:
    that exit ended the stay before."""

    EARLY = TODAY - 5 * DAY
    BACK = (RegulatoryStatus.ACTIVE, EARLY, None)
    #: Nobody ever said the first stay in force: so it reads with the other answers.
    UNSAID = (RegulatoryStatus.WITHDRAWN, None, None)

    #: What became of the exit before the module went off.
    TOLD = pytest.mark.parametrize("told", ["sent", "in force", "in effect before"])

    async def _out(self, world: World, told: str, *, answered: bool = False) -> DossierModel:
        """In the photo, answered or not, then out from ``GONE``: that exit's
        procedure, and what became of it."""
        await add_meter(world, EAN[0])
        await _photographed(world)
        if answered:
            await _confirm(world)
        out = await dossier(world, (await route(world, _exit(world, GONE, at=BEFORE))).dossiers[0])
        if told != "draft":
            await _send(world, out)
        await _sync(world, out.id)
        if told.startswith("in"):
            out = await self._takes_effect(
                world, out, on=GONE + 3 * DAY if told == "in effect before" else None
            )
        await _left_on(world, GONE, EAN[0])
        return out

    async def _takes_effect(
        self, world: World, out: DossierModel, *, on: D | None = None
    ) -> DossierModel:
        """``on``: another day than the one its signature gives."""
        await _signed(world, out, day=GONE)
        out = await dossier(world, out.id)
        out.effective_date = on or out.effective_date
        await world.session.flush()
        await _in_force(world, out, on=on or TODAY)
        return out

    async def _back(self, world: World, told: str, *, answered: bool = False) -> DossierModel:
        """The same, back while the module was off: it is asked about."""
        out = await self._out(world, told, answered=answered)
        await add_meter(world, EAN[0], start=self.EARLY)
        await _off_and_on(world)
        assert await _photographed(world) == {EAN[0]: "added" if answered else "present"}
        return out

    async def _said(self, world: World, choice: Choice = Choice.ACTIVE, **given: Any) -> None:
        await _confirm(world, _choice(world, EAN[0], choice, **given))

    async def _rows(self, world: World) -> list[tuple]:
        return [tuple(row[1:]) for row in await _core(world)]

    @TOLD
    async def test_it_is_active_from_its_own_day(self, db_session, told):
        world = await make_world(db_session)
        out = await self._back(world, told)

        await self._said(world)

        assert await self._rows(world) == [self.UNSAID, self.BACK]
        assert await _lines(world) == []
        if told == "sent":
            await self._takes_effect(world, out)
            assert await self._rows(world) == [self.UNSAID, self.BACK]

    @pytest.mark.parametrize(
        ("told", "until"),
        [
            ("sent", EARLY - DAY),
            ("in force", None),
            ("in effect before", GONE + 2 * DAY),
        ],
    )
    async def test_after_an_ordinary_cut_too(self, db_session, told, until):
        """The starting state was answered: its first stay, in force, is over.
        It keeps the last day it had, if it had one."""
        world = await make_world(db_session)
        out = await self._back(world, told, answered=True)
        before = await self._rows(world)

        await self._said(world)

        first = (RegulatoryStatus.ENDED, None, until) if until else before[0]
        assert await self._rows(world) == [first, self.BACK]
        assert first[0] == RegulatoryStatus.ENDED
        assert await _lines(world) == []
        if told == "sent":
            await self._takes_effect(world, out)
            assert await self._rows(world) == [first, self.BACK]

    @pytest.mark.parametrize("answered", [False, True])
    async def test_from_the_day_the_manager_gives(self, db_session, answered):
        world = await make_world(db_session)
        await self._back(world, "sent", answered=answered)

        await self._said(world, effective_date=TODAY - DAY)

        assert (await self._rows(world))[1:] == [(RegulatoryStatus.ACTIVE, TODAY - DAY, None)]

    @pytest.mark.parametrize("answered", [False, True])
    async def test_its_own_exit_ends_it(self, db_session, answered):
        world = await make_world(db_session)
        await self._back(world, "in effect before", answered=answered)
        await self._said(world)
        first, _back = await self._rows(world)

        await _told_core(world, _exit(world, AFTER, at=NOW - HOUR / 8))

        assert await _lines(world) == [("meter_removed", AFTER.isoformat())]
        assert await self._rows(world) == [first, (RegulatoryStatus.LEAVING, self.EARLY, None)]
        await _all_in_force(world, {AFTER})
        last = (RegulatoryStatus.ENDED, self.EARLY, AFTER - DAY)
        assert await self._rows(world) == [first, last]

    async def test_found_gone_then_back_the_same(self, db_session):
        """Its exit was not announced either: a photo found it, and the answer
        was « ended »."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await _confirm(world)
        await _left_on(world, GONE, EAN[0])
        await _off_and_on(world)
        assert await _photographed(world) == {EAN[0]: "removed"}
        await self._said(world, Choice.ENDED, effective_date=GONE - DAY)
        first = (RegulatoryStatus.ENDED, None, GONE - DAY)
        assert await self._rows(world) == [first]

        await add_meter(world, EAN[0], start=self.EARLY)
        await _off_and_on_again(world)
        assert await _photographed(world) == {EAN[0]: "added"}
        await self._said(world)

        assert await self._rows(world) == [first, self.BACK]

    async def test_it_is_asked_about_no_more(self, db_session):
        world = await make_world(db_session)
        await self._back(world, "sent")
        await self._said(world)

        await _off_and_on_again(world)

        assert await _photographed(world) == {}

    @TOLD
    @pytest.mark.parametrize("known", [False, True], ids=["added", "already authorised"])
    async def test_announced_late_it_is_there_already(self, db_session, told, known):
        """The core says the comeback once it is answered: nothing to file."""
        world = await make_world(db_session)
        await self._back(world, told)
        await self._said(world)

        again = _entry(world, self.EARLY, at=NOW - HOUR / 8)
        if known:
            again = dataclasses.replace(
                again, payload={**again.payload, "already_authorised": True}
            )
        await _told_core(world, again)

        assert await _lines(world) == []
        assert await self._rows(world) == [self.UNSAID, self.BACK]

    @pytest.mark.parametrize("answered", [False, True])
    async def test_a_day_still_to_come_is_authorised_until_then(self, db_session, answered):
        world = await make_world(db_session)
        await self._back(world, "in force", answered=answered)

        await self._said(world, effective_date=AFTER)

        assert (await self._rows(world))[-1] == (RegulatoryStatus.AUTHORIZED, AFTER, None)
        await _job(world, AFTER)
        assert (await self._rows(world))[-1] == (RegulatoryStatus.ACTIVE, AFTER, None)

    async def test_an_exit_sent_before_the_photo_is_taken_again(self, db_session):
        """In a draft at the first photo of the comeback, sent before the next."""
        world = await make_world(db_session)
        out = await self._back(world, "draft")
        await _send(world, out)
        await _off_and_on_again(world)
        assert await _photographed(world) == {EAN[0]: "present"}

        await self._said(world)

        assert (await self._rows(world))[-1] == self.BACK

    async def test_nor_is_it_back_once_that_exit_lapsed(self, db_session):
        """Lapsed before the photo is taken again: the GRD never had it out."""
        world = await make_world(db_session)
        out = await self._back(world, "sent")
        await _lapse(world, out)
        await _off_and_on_again(world)
        assert await _photographed(world) == {EAN[0]: "present"}

        await self._said(world)

        assert (await self._rows(world))[-1] == (RegulatoryStatus.ACTIVE, None, None)

    async def test_announced_late_after_an_exit_said_and_undone(self, db_session):
        """The take-back of that exit is no entry: the comeback is the last."""
        world = await make_world(db_session)
        await self._back(world, "in force")
        await self._said(world)
        at = NOW - HOUR / 8
        out = await dossier(world, (await route(world, _exit(world, AFTER, at=at))).dossiers[0])
        await _send(world, out)
        await _told_core(world, _entry(world, AFTER, reason=TAKEN_BACK, correction="undone", at=at))
        told = await _lines(world)

        await _told_core(world, _entry(world, self.EARLY, at=at))

        assert await _lines(world) == told == [("meter_added", AFTER.isoformat())]

    # -- what it leaves as it was ------------------------------------------------------

    async def test_the_module_never_off_that_exit_ends_its_stay(self, db_session):
        """The question is still about the stay the exit ends."""
        world = await make_world(db_session)
        out = await self._out(world, "sent")
        await self._said(world)
        assert await self._rows(world) == [(RegulatoryStatus.LEAVING, None, None)]

        await self._takes_effect(world, out)

        ((status, _first, last),) = await self._rows(world)
        assert (status, last) == (RegulatoryStatus.ENDED, out.effective_date - DAY)

    @pytest.mark.parametrize("answered", [False, True])
    async def test_an_exit_sent_since_the_photo_is_still_to_come(self, db_session, answered):
        """Known limit: a page opened before that sending says « in force » of a
        meter the GRD is told is out. The badge says so."""
        world = await make_world(db_session)
        out = await self._back(world, "draft", answered=answered)
        await _send(world, out)

        await self._said(world)

        assert (await self._rows(world))[-1][0] == RegulatoryStatus.LEAVING

    async def test_not_notified_and_in_progress_are_as_they_were(self, db_session):
        world = await make_world(db_session)
        await self._back(world, "sent")

        await self._said(world, Choice.IN_PROGRESS, sent_date=TODAY)

        pending = (RegulatoryStatus.PENDING_GRD, None, None)
        assert await self._rows(world) == [self.UNSAID, pending]


class TestAMeterFoundGoneThatIsBack:
    @pytest.mark.parametrize("first", [Choice.ACTIVE, Choice.IN_PROGRESS])
    async def test_is_asked_about_no_more(self, db_session, first):
        """Out, then back in, the module off both times: nobody has anything to
        tell of it."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        sent = TODAY if first == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], first, sent_date=sent))
        await _off_and_on(world)
        await db_session.execute(text("UPDATE meter_data SET end_date = DATE '2026-10-20'"))
        assert await _photographed(world) == {EAN[0]: "removed"}

        await set_subscription(world, active=False, at=NOW + HOUR)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW + HOUR))
        await db_session.execute(text("UPDATE meter_data SET end_date = NULL"))
        await set_subscription(world, active=True, at=NOW + 2 * HOUR)

        assert await _photographed(world) == {}
        assert await asked(world) == []
        assert await _lines(world) == []


class TestAStepSentSinceAnOlderPhoto:
    """It is read after the answer's, once both are in force too."""

    async def _in_force_too(self, world: World) -> None:
        """Everything the GRD was told takes effect, then a month goes by."""
        for procedure in await procedures(world):
            if procedure.effective_date is None:
                if procedure.status == ProcedureStatus.DRAFT:
                    await _send(world, procedure)
                await _signed(world, procedure, day=TODAY)
                assert procedure.effective_date is not None
                await _in_force(world, procedure, on=procedure.effective_date)
        for days in (0, 1, 30):
            await _job(world, LATER + days * DAY)

    @pytest.mark.parametrize("answer", [Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_the_exit_ends_the_entry(self, db_session, answer):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await _left_on(world, LATER, EAN[0])
        (exit_,) = (await route(world, _exit(world, LATER))).dossiers
        await _send(world, await dossier(world, exit_))
        await _installed(world)
        sent_date = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent_date))

        await self._in_force_too(world)

        assert await _rows_of(world, EAN[0]) == [RegulatoryStatus.ENDED]
        steps = await steps_of(db_session, world.id_community, world.operation, EAN[0])
        assert in_on(AFTER.isoformat(), steps, steps) is False

    @pytest.mark.parametrize("answer", [Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_the_comeback_follows_the_exit(self, db_session, answer):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))
        await _off_and_on(world)
        await db_session.execute(text("UPDATE meter_data SET end_date = DATE '2026-10-20'"))
        assert await _photographed(world) == {EAN[0]: "removed"}
        await add_meter(world, EAN[0], start=LATER)
        (back,) = (await route(world, _entry(world, LATER))).dossiers
        await _send(world, await dossier(world, back))
        await _installed(world)
        sent_date = TODAY if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent_date))

        await self._in_force_too(world)

        assert await _rows_of(world, EAN[0]) == [RegulatoryStatus.ENDED, RegulatoryStatus.ACTIVE]

    async def test_it_is_still_asked_about_the_next_time(self, db_session):
        """The question is written after it: what was said last still follows."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _photographed(world)
        left = TODAY - 2 * DAY
        (exit_,) = (await route(world, _exit(world, left))).dossiers
        await _send(world, await dossier(world, exit_))
        await _left_on(world, left, EAN[0])
        await _installed(world)
        assert await _photographed(world) == {EAN[0]: "present"}
        await _off_and_on(world)

        assert await _photographed(world) == {EAN[0]: "present"}

    async def test_nor_does_an_exit_undone_unseen_count(self, db_session):
        """The CRM forgot an exit in force: its take-back is filed when the
        module comes back (``engine.reconcile``), and the meter is not asked
        about."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))
        gone = D(2026, 10, 1)
        await route(world, _exit(world, gone, at=BEFORE))
        await _posted(world, in_force=True)
        for change in await changes(world):
            change.detected_at = BEFORE
        await _off_and_on(world)
        assert await _photographed(world) == {}
        assert await _lines(world) == [("meter_added", gone.isoformat())]
        await _left_on(world, LATER, EAN[0])
        (exit_,) = (await route(world, _exit(world, LATER))).dossiers
        await _send(world, await dossier(world, exit_))
        await _off_and_on(world)
        assert await _photographed(world) == {}

        steps = await steps_of(db_session, world.id_community, world.operation, EAN[0])
        carried = since_photo([s for s in steps if s.carried])
        assert in_on(TODAY.isoformat(), carried, steps) is True
        assert in_on(AFTER.isoformat(), carried, steps) is False


class TestACorrectionWithNoLastEvent:
    """Nothing more is to come of it, and the answer brings the badges in line
    at once: the entry's row is written with what was sent of its exit."""

    async def _answered(self, world: World) -> None:
        for procedure in await procedures(world):
            if procedure.status == ProcedureStatus.DRAFT:
                await _send(world, procedure)
        await _confirm(world, _choice(world, EAN[0], Choice.IN_PROGRESS, sent_date=TODAY))
        assert await _rows_of(world, EAN[0]) == [RegulatoryStatus.LEAVING]

    async def test_an_older_core_does_not_say_which_is_the_last(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await _told_core(world, _exit(world, LATER))
        moved = _corrected(world, "c", ("in", LATER, TAKEN_BACK), ("out", AFTER, MOVED))
        await _told_core(world, *moved, flagged=False)

        await self._answered(world)

    async def test_the_module_was_off_when_it_came(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _photographed(world)
        await _told_core(world, _exit(world, LATER, at=BEFORE))
        back, moved = _flagged(
            _corrected(world, "c", ("in", LATER, TAKEN_BACK), ("out", AFTER, MOVED))
        )
        await _told_core(world, dataclasses.replace(back, occurred_at=BEFORE), flagged=False)
        await set_subscription(world, active=False, at=NOW - 2 * HOUR)
        missed = dataclasses.replace(moved, occurred_at=NOW - 2 * HOUR)
        assert (await route(world, missed)).outcome == EventOutcome.MODULE_DISABLED
        await set_subscription(world, active=True, at=NOW - HOUR)
        await _told_core(world, _exit(world, AFTER + DAY))

        await self._answered(world)


class TestAnExitOnTheFirstDay:
    """A meter taken out on the very day its record starts: the CRM writes over
    that record, and says an exit on that day, in no correction. It takes no
    step back: the GRD is told of both."""

    @pytest.mark.parametrize("answer", [Choice.NOT_NOTIFIED, Choice.ACTIVE])
    @pytest.mark.parametrize("order", ["answered first", "exit first"])
    @pytest.mark.parametrize("correction", [None, "c"])
    async def test_is_told_after_the_entry(self, db_session, order, answer, correction):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _photographed(world)

        if order == "answered first":
            await _confirm(world, _choice(world, EAN[0], answer))
        out = [_exit(world, SINCE)] if correction is None else []
        await _told_core(world, *(out or _corrected(world, correction, ("out", SINCE, MOVED))))
        if order == "exit first":
            await _confirm(world, _choice(world, EAN[0], answer))

        entry = [("meter_added", None)] if answer == Choice.NOT_NOTIFIED else []
        assert await _lines(world) == [*entry, ("meter_removed", SINCE.isoformat())]


#: What becomes of a second correction: in its draft, or never told as the first.
SECOND = pytest.mark.parametrize("second", ["waits", "nor the next"])


class TestAnEntryOnTheDayItLeft:
    async def test_undoes_the_exit_nobody_told(self, db_session, tmp_path):
        """As any other: it never left. (Only an entry has a record to write
        over, above.)"""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert [kind for kind, _day in await _lines(world)] == ["meter_removed"]

        await _told_core(world, _entry(world, GONE))

        assert await _lines(world) == []


class TestAnEntryWhoseCorrectionTheGrdHasNot:
    """The entry, never told, was corrected, and the GRD does not have that
    either: what the CRM has now is told, and nothing else."""

    async def _corrected(self, world: World, how: str, *steps: tuple) -> None:
        await add_meter(world, EAN[0], start=SINCE)
        await _photographed(world)
        await _told_core(world, *_corrected(world, "c", ("out", SINCE, TAKEN_BACK), *steps))
        await self._never_told(world, how)

    async def _never_told(self, world: World, how: str) -> None:
        corrective = (await procedures(world))[-1]
        if how == "left out":
            (first, *_) = await active_changes(world, corrective.id)
            await _procedures(world).exclude_change(
                world.id_community, corrective.id, first.id, reason="unknown", actor="manager-1"
            )
            return
        await _send(world, corrective)
        await (_refuse if how == "refused" else _lapse)(world, corrective)

    @pytest.mark.parametrize("how", ["refused", "lapsed", "left out"])
    async def test_moved_it_is_told_on_the_day_the_crm_has(self, db_session, how):
        world = await make_world(db_session)
        moved, later = SINCE + 5 * DAY, SINCE + 20 * DAY
        await self._corrected(world, how, ("in", moved, MOVED))

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_added", moved.isoformat())]
        # Which is the day the core takes it back on.
        await _told_core(
            world, *_corrected(world, "c2", ("out", moved, TAKEN_BACK), ("in", later, MOVED))
        )
        assert await _lines(world) == [("meter_added", later.isoformat())]

    @SECOND
    @pytest.mark.parametrize("how", ["refused", "lapsed", "left out"])
    async def test_moved_again_it_is_told_on_its_last_day(self, db_session, how, second):
        world = await make_world(db_session)
        moved, later = SINCE + 5 * DAY, SINCE + 20 * DAY
        await self._corrected(world, how, ("in", moved, MOVED))
        await _told_core(
            world, *_corrected(world, "c2", ("out", moved, TAKEN_BACK), ("in", later, MOVED))
        )
        if second == "nor the next":
            await self._never_told(world, how)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_added", later.isoformat())]

    @pytest.mark.parametrize("how", ["refused", "lapsed", "left out"])
    async def test_moved_back_it_is_told_on_its_first_day(self, db_session, how):
        """The second correction takes back all the first said: it leaves nothing
        to send, and the new day the first gave is no longer the meter's."""
        world = await make_world(db_session)
        moved = SINCE + 5 * DAY
        await self._corrected(world, how, ("in", moved, MOVED))
        await _told_core(
            world, *_corrected(world, "c2", ("out", moved, TAKEN_BACK), ("in", SINCE, MOVED))
        )

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_added", SINCE.isoformat())]

    @pytest.mark.parametrize("how", ["lapsed", "left out"])  # an exit has no refusal
    @pytest.mark.parametrize("moved_first", [False, True])
    async def test_deleted_nothing_is_told(self, db_session, how, moved_first):
        world = await make_world(db_session)
        moved = SINCE + 5 * DAY
        await self._corrected(world, how, *[("in", moved, MOVED)] * moved_first)
        if moved_first:
            await _told_core(world, *_corrected(world, "c2", ("out", moved, TAKEN_BACK)))
            await self._never_told(world, how)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == []


class TestAnEventThatCannotBeRead:
    """Not the annexe's business: skipped, as any other, never set aside."""

    async def test_with_the_module_off(self, db_session):
        world = await make_world(db_session, active=False)

        unreadable = event(world, "operation.meter_removed", payload={})

        assert (await route(world, unreadable)).outcome == EventOutcome.MODULE_DISABLED

    async def test_older_than_the_activation(self, db_session):
        world = await make_world(db_session)
        await _off_and_on(world)

        unreadable = event(world, "operation.meter_removed", payload={}, at=NOW - 3 * HOUR)

        assert (await route(world, unreadable)).outcome == EventOutcome.BEFORE_ACTIVATION
