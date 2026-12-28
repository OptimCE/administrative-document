"""A baseline nobody answered before the module went off, and what the core is
told right after an answer.

What the core announces meanwhile, and wherever the answer falls among it, is
``test_baseline_matrix.py``.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import select, text

from engine import photo
from engine.baseline import Choice, ChoiceIn, ask_key, item_key, left_since_photo
from engine.photo import renamed
from engine.steps import in_on, in_order, steps_of
from shared.const import (
    ChangeStatus,
    EventOutcome,
    ProcedureDocumentStatus,
    ProcedureStatus,
    RegulatoryStatus,
)
from shared.models.local_models import ChangeModel, ModuleActivationModel
from tests.conftest import create_sharing_operation
from tests.engine import test_baseline_matrix as baseline_matrix
from tests.engine.baseline_space import SINCE
from tests.engine.test_baseline_asks import _asking_plugin
from tests.engine.test_baseline_matrix import _core, _posted, _service, photographed
from tests.engine.test_corrected_steps import MOVED
from tests.engine.test_corrections import _corrected, _job, _member_with_a_user, _on
from tests.engine.test_known_entry import known
from tests.engine.test_moves import _entry, _exit, _send, _sync
from tests.engine.test_tidying import TAKEN_BACK, _lapse, _put_off, _waiting
from tests.engine.test_tidying import _service as _procedures
from tests.engine.test_tidying import _told as _told_core
from tests.engine.world import (
    EAN,
    NOW,
    World,
    active_changes,
    add_key,
    add_meter,
    asked,
    baseline_procedure,
    changes,
    dossier,
    event,
    make_world,
    pieces,
    procedures,
    route,
    set_subscription,
)
from tests.notifications import notifications_of

D = datetime.date
HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(days=1)
METER = 1
LATER, AFTER = D(2026, 12, 1), D(2027, 1, 1)
BEFORE = NOW - 3 * HOUR  #: when the module is still on, in ``_off_and_on``


async def _not_now(*_args, **_kwargs) -> list[int]:
    raise AssertionError("a meter midway is not to be tidied")


async def _installed(world: World, *, back: bool = False) -> None:
    """This version comes after one that wrote no step with the photo, nor with
    a change which step of the photo it takes back. ``back``: after this one,
    put back to that one for a while; only the photo's steps are gone."""
    period = (await _periods(world))[-1]
    then = dict(period.baseline_json or {})
    then["items"] = [{k: v for k, v in i.items() if k != "photo_day"} for i in then["items"]]
    period.baseline_json = then
    questions = await asked(world)
    for change in await changes(world):
        payload = dict(change.payload_json or {})
        if not back and payload.get("takes_back") in {q.id for q in questions}:
            del payload["takes_back"]
            change.payload_json = payload
    for question in questions:
        await world.session.delete(question)
    await world.session.flush()


async def _record_ends(world: World, day: D, ean: str = EAN[0]) -> None:
    """The CRM's record of the meter ends: ``day`` is its first day out, as
    crm-backend announces the exit."""
    await world.session.execute(
        text("UPDATE meter_data SET end_date = :d WHERE ean = :e"), {"d": day - DAY, "e": ean}
    )


async def _off_and_on(world: World) -> None:
    """Off, then on again, two hours before the events of the test's day."""
    await set_subscription(world, active=False, at=NOW - 2 * HOUR)
    # The first event since closes the period.
    result = await route(world, _entry(world, LATER, ean=EAN[3], at=NOW - 2 * HOUR))
    assert result.outcome == EventOutcome.MODULE_DISABLED
    await set_subscription(world, active=True, at=NOW - HOUR)


def _asked(view, *, of: str = "meter") -> dict[str, str]:
    return {i["subject_ref"]: i["change"] for i in view["items"] if i["subject_type"] == of}


def _choice(world: World, ean: str, choice: Choice, **kw) -> ChoiceIn:
    return ChoiceIn(item_key(METER, world.operation, ean), choice, **kw)


async def _confirm(world: World, *choices: ChoiceIn) -> None:
    await _service(world).confirm_baseline(world.id_community, list(choices), actor="admin")


async def _lines(world: World, ean: str = EAN[0]) -> list[tuple[str, str | None]]:
    """What the drafts tell of the meter."""
    return [
        (c.kind, c.payload_json.get("effective_date"))
        for draft in await procedures(world)
        if draft.status == ProcedureStatus.DRAFT
        for c in await active_changes(world, draft.id)
        if c.subject_ref == ean
    ]


async def _periods(world: World) -> list[ModuleActivationModel]:
    return list(
        await world.session.scalars(
            select(ModuleActivationModel)
            .where(ModuleActivationModel.id_community == world.id_community)
            .order_by(ModuleActivationModel.id)
        )
    )


class TestTheModuleOffThenOn:
    async def test_the_same_task_asks_about_the_community_as_it_is_now(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await add_meter(world, EAN[1])
        await add_key(world)
        await _service(world).baseline(world.id_community)
        task = await baseline_procedure(world)

        await _off_and_on(world)
        await db_session.execute(
            text("UPDATE meter_data SET end_date = DATE '2026-10-01' WHERE ean = :e"),
            {"e": EAN[1]},
        )
        await db_session.execute(
            text("UPDATE meter_data SET start_date = DATE '2025-06-10' WHERE ean = :e"),
            {"e": EAN[0]},
        )
        await add_meter(world, EAN[2])
        view = await _service(world).baseline(world.id_community)

        assert (view["status"], view["kind"]) == ("pending", "first")
        assert _asked(view) == {EAN[0]: "present", EAN[2]: "present"}
        assert {c.subject_ref: c.payload_json["photo_day"] for c in await asked(world)} == {
            EAN[0]: "2025-06-10",
            EAN[2]: "2025-06-01",
        }
        (only,) = await procedures(world, with_baseline=True)
        assert task is not None and only.id == task.id
        assert only.status == ProcedureStatus.DRAFT

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert (await baseline_procedure(world)).status == ProcedureStatus.IN_FORCE
        first, second = await _periods(world)
        assert first.baseline_confirmed_at is None and second.baseline_confirmed_at is not None
        (draft,) = await procedures(world)
        core = await db_session.execute(
            text(
                "SELECT subject_ref, regulatory_ref FROM regulatory_link_status "
                "WHERE subject_type = 1 ORDER BY 1"
            )
        )
        # Nothing about the one that left; the other names the procedure to do.
        assert [tuple(row) for row in core] == [
            (EAN[0], str(draft.id)),
            (EAN[2], str(task.id)),
        ]

    async def test_a_day_put_right_before_the_module_went_off(self, db_session):
        """The CRM gave the entry another one since: the first is nobody's."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _service(world).baseline(world.id_community)
        right = known(world, day=SINCE - 5 * DAY, correction="k", previous=SINCE, at=BEFORE)
        await route(world, right)
        await db_session.execute(text("UPDATE meter_data SET start_date = DATE '2025-06-10'"))
        await _off_and_on(world)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        ((_id, status, first, _last),) = await _core(world)
        assert (status, first) == (RegulatoryStatus.ACTIVE, None)

    async def test_an_entry_moved_before_the_module_went_off(self, db_session):
        """Its correction waits in a draft: the question is still about the
        entry on its first day, the one that correction takes back."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _service(world).baseline(world.id_community)
        moved = SINCE - 5 * DAY
        await route(world, _exit(world, SINCE, reason=TAKEN_BACK, correction="c", at=BEFORE))
        await route(world, _entry(world, moved, reason=MOVED, correction="c", at=BEFORE))
        await db_session.execute(text("UPDATE meter_data SET start_date = :d"), {"d": moved})
        await _off_and_on(world)

        await _service(world).baseline(world.id_community)
        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == SINCE.isoformat()
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert await _lines(world) == [("meter_added", moved.isoformat())]

    @pytest.mark.parametrize("comeback", [False, True])
    async def test_an_entry_moved_while_the_module_was_off(self, db_session, comeback):
        """Its exit was planned before: the module missed the correction, and
        the next one takes the entry back on the day the CRM has now."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _service(world).baseline(world.id_community)
        await route(world, _exit(world, LATER, at=BEFORE))
        if comeback:
            await route(world, _entry(world, AFTER, at=BEFORE))
        missed, moved = SINCE + 5 * DAY, SINCE + 10 * DAY
        await db_session.execute(
            text("UPDATE meter_data SET start_date = :d, end_date = :e"),
            {"d": missed, "e": LATER - DAY},
        )
        await _off_and_on(world)

        await _service(world).baseline(world.id_community)
        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == missed.isoformat()

        back = [("out", AFTER, TAKEN_BACK)] if comeback else []
        again = [("in", AFTER, MOVED)] if comeback else []
        await _told_core(
            world,
            *_corrected(
                world,
                "c",
                *back,
                ("in", LATER, TAKEN_BACK),
                ("out", missed, TAKEN_BACK),
                ("in", moved, MOVED),
                ("out", LATER, MOVED),
                *again,
            ),
        )
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert await _lines(world) == [
            ("meter_added", moved.isoformat()),
            ("meter_removed", LATER.isoformat()),
            *([("meter_added", AFTER.isoformat())] if comeback else []),
        ]

    async def test_a_meter_that_left_and_came_back_before_it_went_off(self, db_session):
        """Both filed: the question is about its first stay, not the one the
        CRM has now."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _service(world).baseline(world.id_community)
        left, back = D(2026, 10, 20), D(2026, 10, 25)
        await route(world, _exit(world, left, at=BEFORE))
        await route(world, _entry(world, back, at=BEFORE))
        await db_session.execute(text("UPDATE meter_data SET end_date = :d"), {"d": left - DAY})
        await add_meter(world, EAN[0], start=back)
        await _off_and_on(world)

        await _service(world).baseline(world.id_community)

        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == SINCE.isoformat()
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert await _lines(world) == [
            ("meter_added", None),
            ("meter_removed", left.isoformat()),
            ("meter_added", back.isoformat()),
        ]

    async def test_an_exit_in_force_and_a_comeback_sent_before_it_went_off(self, db_session):
        """Said active, the meter was until its exit: the core has a row for the
        comeback already, and refused one that covers its days."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE)
        await _service(world).baseline(world.id_community)
        today = NOW.date()
        await route(world, _exit(world, today, at=BEFORE))
        await _posted(world, in_force=True)
        await route(world, _entry(world, LATER, at=BEFORE))
        await _posted(world, in_force=False)
        await db_session.execute(text("UPDATE meter_data SET end_date = :d"), {"d": today - DAY})
        await add_meter(world, EAN[0], start=LATER)
        await _off_and_on(world)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))

        rows = {status: (first, last) for _id, status, first, last in await _core(world)}
        assert rows[RegulatoryStatus.ENDED] == (SINCE, today - DAY)
        assert RegulatoryStatus.ACTIVE not in rows

    async def test_the_core_s_events_are_filed(self, db_session):
        """They all failed: the second photo opened a second task."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        await _off_and_on(world)

        result = await route(world, _exit(world, LATER))

        assert result.outcome == EventOutcome.ROUTED
        assert await _lines(world) == [("meter_removed", LATER.isoformat())]

    @pytest.mark.parametrize("answer", [Choice.ACTIVE, Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_a_meter_with_steps_filed_since_the_first_photo(self, db_session, answer):
        """The question about it goes on: the answer files what it would have
        had the module never been off."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        await _record_ends(world, LATER)
        await route(world, _exit(world, LATER, at=BEFORE))
        await _off_and_on(world)

        view = await _service(world).baseline(world.id_community)
        assert _asked(view) == {EAN[0]: "present"}
        await route(world, _entry(world, AFTER))
        sent = NOW.date() if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent))

        since = [("meter_removed", LATER.isoformat()), ("meter_added", AFTER.isoformat())]
        first = [("meter_added", None)] if answer == Choice.NOT_NOTIFIED else []
        assert await _lines(world) == first + since
        kinds = [
            s.kind
            for s in await steps_of(db_session, world.id_community, world.operation, EAN[0])
            if s.carried
        ]
        assert kinds == ["meter_added", "meter_removed", "meter_added"]

    async def test_a_meter_filed_since_the_first_photo_is_not_asked_about(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        await add_meter(world, EAN[1], start=NOW.date())
        await route(world, _entry(world, NOW.date(), ean=EAN[1], at=BEFORE))
        await _off_and_on(world)

        view = await _service(world).baseline(world.id_community)

        assert _asked(view) == {EAN[0]: "present"}
        assert await _lines(world, EAN[1]) == [("meter_added", NOW.date().isoformat())]

    async def test_what_the_module_missed_about_a_meter_it_asks_about(self, db_session):
        """Its exit was filed, it came back while the module was off: the CRM
        has it in another stay, and the question is about that one."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        (question,) = await asked(world)
        left = D(2026, 10, 20)
        await route(world, _exit(world, left, at=BEFORE))
        await db_session.execute(text("UPDATE meter_data SET end_date = DATE '2026-10-19'"))
        await add_meter(world, EAN[0], start=D(2026, 10, 25))
        await _off_and_on(world)

        view = await _service(world).baseline(world.id_community)

        assert _asked(view) == {EAN[0]: "present"}
        await db_session.refresh(question)
        assert question.status == ChangeStatus.CANCELLED
        (anew,) = await asked(world)
        assert anew.payload_json["photo_day"] == "2026-10-25"

    async def test_a_request_opened_since_is_not_asked_about(self, db_session, tmp_path):
        """An operation created after the first photo: its request waits in a
        draft, with its meter."""
        world = await make_world(db_session, plugin=_asking_plugin(tmp_path))
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        new = await create_sharing_operation(db_session, id_community=world.id_community, name="B")
        created = event(
            world,
            "operation.created",
            payload={"id_sharing_operation": new, "type": 2},
            aggregate=("operation", str(new)),
            at=BEFORE,
        )
        assert (await route(world, created)).outcome == EventOutcome.ROUTED
        await _off_and_on(world)

        view = await _service(world).baseline(world.id_community)

        keys = [i["key"] for i in view["items"]]
        assert ask_key("FAKE_OPENING", world.operation) in keys
        assert ask_key("FAKE_OPENING", new) not in keys
        await _confirm(world)
        assert len([p for p in await procedures(world) if p.id_sharing_operation == new]) == 1

    async def test_the_second_baseline_unanswered_too(self, db_session):
        """What the module missed the first time off is still asked about after
        the second one."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _confirm(world)
        await _off_and_on(world)
        await db_session.execute(text("UPDATE meter_data SET end_date = DATE '2026-10-31'"))
        await add_meter(world, EAN[1], start=D(2026, 10, 25))
        view = await _service(world).baseline(world.id_community)
        assert _asked(view) == {EAN[0]: "removed", EAN[1]: "added"}
        rows = [c.id for c in await asked(world)]

        await set_subscription(world, active=False, at=NOW + HOUR)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW + HOUR))
        await set_subscription(world, active=True, at=NOW + 2 * HOUR)
        view = await _service(world).baseline(world.id_community)

        assert (view["kind"], _asked(view)) == (
            "reactivation",
            {EAN[0]: "removed", EAN[1]: "added"},
        )
        again = [c.id for c in await asked(world)]
        assert again == rows
        assert len(await procedures(world, with_baseline=True)) == 2

    async def test_the_second_one_about_an_exit_older_than_the_entry_in_force(self, db_session):
        """The CRM's record of the entry was replaced by an older one, over
        since, while the module was off: the question about that exit goes on."""
        world = await make_world(db_session)
        await route(world, event(world, "operation.renamed", at=BEFORE))  # nothing to ask
        await route(world, _entry(world, D(2026, 10, 20), at=BEFORE))
        await _posted(world, in_force=True)
        await _off_and_on(world)
        await add_meter(world, EAN[0], start=D(2026, 10, 1), end=D(2026, 10, 10))
        view = await _service(world).baseline(world.id_community)
        assert _asked(view) == {EAN[0]: "removed"}
        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == "2026-10-11"

        await set_subscription(world, active=False, at=NOW + HOUR)
        await route(world, _entry(world, LATER, ean=EAN[3], at=NOW + HOUR))
        await set_subscription(world, active=True, at=NOW + 2 * HOUR)
        await _service(world).baseline(world.id_community)

        assert [c.id for c in await asked(world)] == [question.id]


class TestAPhotoOfAnOlderVersion:
    """Unanswered when this version is installed: that one wrote no step with
    the photo, and filed what the core announced since."""

    async def _taken(self, world: World) -> None:
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)

    async def test_an_exit_filed_since_follows_the_entry(self, db_session):
        """The meter is on the photo no more, and the question about it stays."""
        world = await make_world(db_session)
        await self._taken(world)
        left = NOW.date() - 2 * DAY
        await route(world, _exit(world, left))
        await db_session.execute(
            text("UPDATE meter_data SET end_date = :last"), {"last": left - DAY}
        )
        await _installed(world)

        view = await _service(world).baseline(world.id_community)
        assert _asked(view) == {EAN[0]: "present"}
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_added", None), ("meter_removed", left.isoformat())]

    async def test_what_was_put_off_since_stays_put_off(self, db_session):
        """With the comeback that waits with it, and the event each comes from."""
        world = await make_world(db_session)
        await self._taken(world)
        leaving, coming = _exit(world, LATER), _entry(world, AFTER)
        (draft,) = (await route(world, leaving)).dossiers
        await route(world, coming)
        await _put_off(world, await dossier(world, draft), LATER)
        await _installed(world)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        entry, exit_, back = await _waiting(world)
        assert [_on(c) for c in (entry, exit_, back)] == [None, LATER, AFTER]
        assert exit_.status == back.status == int(ChangeStatus.DEFERRED)
        assert exit_.payload_json["deferred"]["by"] == "manager-1"
        assert back.payload_json["deferred"]["waits_with"] == exit_.id
        assert [c.source_event_id for c in (exit_, back)] == [leaving.event_id, coming.event_id]

    @pytest.mark.parametrize("answer", [Choice.ACTIVE, Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_an_exit_sent_since_still_ends_it(self, db_session, answer):
        """Its comeback is not taken as known."""
        world = await make_world(db_session)
        await self._taken(world)
        await _record_ends(world, LATER)
        result = await route(world, _exit(world, LATER))
        await _send(world, await dossier(world, result.dossiers[0]))
        await _installed(world)

        assert _asked(await _service(world).baseline(world.id_community)) == {EAN[0]: "present"}
        sent_date = NOW.date() if answer == Choice.IN_PROGRESS else None
        await _confirm(world, _choice(world, EAN[0], answer, sent_date=sent_date))

        rows = {
            Choice.ACTIVE: RegulatoryStatus.LEAVING,
            Choice.NOT_NOTIFIED: RegulatoryStatus.TO_NOTIFY,
            Choice.IN_PROGRESS: RegulatoryStatus.LEAVING,
        }
        assert [row[1] for row in await _core(world)] == [rows[answer]]
        steps = await steps_of(db_session, world.id_community, world.operation, EAN[0])
        assert in_order(steps)
        assert in_on(LATER.isoformat(), steps, steps) is False
        assert (await route(world, _entry(world, AFTER))).outcome == EventOutcome.ROUTED
        entry = [("meter_added", None)] if answer == Choice.NOT_NOTIFIED else []
        assert await _lines(world) == [*entry, ("meter_added", AFTER.isoformat())]

    @pytest.mark.parametrize("left", [LATER, NOW.date() - 2 * DAY], ids=["planned", "gone"])
    async def test_an_exit_sent_since_then_lapsed(self, db_session, left):
        """The meter never left: its comeback changes nothing."""
        world = await make_world(db_session)
        await self._taken(world)
        (sent,) = (await route(world, _exit(world, left))).dossiers
        await _send(world, await dossier(world, sent))
        await db_session.execute(
            text("UPDATE meter_data SET end_date = :last"), {"last": left - DAY}
        )
        await _installed(world)
        assert _asked(await _service(world).baseline(world.id_community)) == {EAN[0]: "present"}
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))
        await route(world, _entry(world, AFTER))
        assert await _lines(world) == [("meter_added", AFTER.isoformat())]

        await _lapse(world, await dossier(world, sent))

        assert await _lines(world) == []

    @pytest.mark.parametrize("left", [LATER, NOW.date() - 2 * DAY], ids=["planned", "gone"])
    async def test_an_exit_sent_since_is_after_the_entry(self, db_session, left):
        """The comeback a manager left out, then deleted in the CRM: the
        operator never heard of it, and has the meter out already."""
        world = await make_world(db_session)
        await self._taken(world)
        (sent,) = (await route(world, _exit(world, left))).dossiers
        await _send(world, await dossier(world, sent))
        await db_session.execute(
            text("UPDATE meter_data SET end_date = :last"), {"last": left - DAY}
        )
        await _installed(world)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))
        (draft,) = (await route(world, _entry(world, AFTER))).dossiers
        (back,) = await active_changes(world, draft)
        await _procedures(world).exclude_change(
            world.id_community, draft, back.id, reason="not_wanted", actor="manager-1"
        )

        await _told_core(world, *_corrected(world, "c", ("out", AFTER, TAKEN_BACK)))

        assert await _lines(world) == []

    async def test_an_exit_in_force_since_and_its_comeback_sent(self, db_session):
        """Said active, the meter had left meanwhile: its row is over, and is
        not in the way of the comeback's."""
        world = await make_world(db_session)
        await self._taken(world)
        await _told_core(world, _exit(world, NOW.date()))
        await _posted(world, in_force=True)
        await _told_core(world, _entry(world, LATER))
        await _posted(world, in_force=False)
        await _installed(world)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))

        rows = [row[1] for row in await _core(world)]
        assert sorted(rows) == [RegulatoryStatus.PENDING_GRD, RegulatoryStatus.ENDED]

    async def test_the_entry_of_a_meter_gone_since_is_moved(self, db_session):
        """The core takes it back on the day the photo had."""
        world = await make_world(db_session)
        await self._taken(world)
        left, moved = NOW.date() - 2 * DAY, SINCE - 5 * DAY
        await route(world, _exit(world, left))
        await db_session.execute(
            text("UPDATE meter_data SET end_date = :last"), {"last": left - DAY}
        )
        await _installed(world)
        await _service(world).baseline(world.id_community)

        await _told_core(
            world,
            *_corrected(
                world,
                "c",
                ("in", left, TAKEN_BACK),
                ("out", SINCE, TAKEN_BACK),
                ("in", moved, MOVED),
                ("out", left, MOVED),
            ),
        )
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [
            ("meter_added", moved.isoformat()),
            ("meter_removed", left.isoformat()),
        ]

    async def test_what_waited_has_a_row_of_its_own(self, db_session):
        """The comeback planned since. Announced again behind the entry, the
        steps keep the order they were announced in (the exit, here, last)."""
        world = await make_world(db_session)
        await self._taken(world)
        await route(world, _exit(world, LATER))
        (draft,) = (await route(world, _entry(world, AFTER))).dossiers
        await _sync(world, draft)
        out, back = await _waiting(world)
        out.payload_json = {**out.payload_json, "announced_again": back.id + 1}
        await _installed(world)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        entry, *since = await _waiting(world)
        assert [_on(c) for c in (entry, *since)] == [None, AFTER, LATER]
        assert all("announced_again" not in c.payload_json for c in since)
        rows = [row[1] for row in await _core(world)]
        assert rows == [RegulatoryStatus.TO_NOTIFY, RegulatoryStatus.TO_NOTIFY]
        # One change to a row: the comeback's is no more that of the first one.
        holds = [
            c.id
            for c in await changes(world)
            if c.kind == "meter_added" and c.payload_json.get("episode", {}).get("origin") == draft
        ]
        assert holds == [since[0].id]

    async def test_its_task_is_the_same(self, db_session):
        world = await make_world(db_session)
        await self._taken(world)
        await _installed(world)

        await route(world, _exit(world, LATER))
        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert len(await procedures(world, with_baseline=True)) == 2  # it, and the draft
        assert await _lines(world) == [("meter_added", None), ("meter_removed", LATER.isoformat())]


def test_a_step_announced_again_is_named_by_its_new_number():
    """Everything one change says of another (``engine.photo``)."""
    said = {
        "corrects": 1,
        "ends": 1,
        "refiled_from": 1,
        "takes_back": 1,
        "deferred": {"by": "m", "waits_with": 1},
        "excluded": {"addition": 1, "answers": 1},
        "refiled": {"into": 9, "change": 1},
        "taken_back": {"by": 1, "answered_by": 1},
    }

    assert renamed(said, {2: 7}) == said
    assert renamed(said, {1: 7}) == {
        "corrects": 7,
        "ends": 7,
        "refiled_from": 7,
        "takes_back": 7,
        "deferred": {"by": "m", "waits_with": 7},
        "excluded": {"addition": 7, "answers": 7},
        "refiled": {"into": 9, "change": 7},
        "taken_back": {"by": 7, "answered_by": 7},
    }


class TestAStepSentBeforeTheAnswer:
    """A manager may mark a procedure as sent while the baseline waits. What the
    photo found is still the older step, and what was sent is not told again."""

    async def test_the_comeback_stays_the_last_word(self, db_session, tmp_path):
        """Found gone, back since: said not notified, its exit is told, and the
        meter is in the operation."""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        (sent,) = (await route(world, _entry(world, LATER))).dossiers
        await _send(world, await dossier(world, sent))

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [("meter_removed", None)]
        steps = await steps_of(world.session, world.id_community, world.operation, EAN[0])
        assert [s.change.kind for s in steps][-2:] == ["meter_removed", "meter_added"]
        # In the operation: it leaves again, and that is told.
        assert (await route(world, _exit(world, AFTER))).outcome == EventOutcome.ROUTED
        assert await _lines(world) == [
            ("meter_removed", None),
            ("meter_removed", AFTER.isoformat()),
        ]

    async def test_an_entry_sent_on_its_new_day_is_not_told_again(self, db_session, tmp_path):
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await _told_core(
            world, *_corrected(world, "c", ("out", SINCE, TAKEN_BACK), ("in", LATER, MOVED))
        )
        (sent,) = await procedures(world)
        await _send(world, sent)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == []
        assert [c.status for c in await asked(world)] == []
        steps = await steps_of(world.session, world.id_community, world.operation, EAN[0])
        assert [_on(s.change) for s in steps if s.carried] == [LATER]

    async def test_in_progress_is_taken_beside_the_new_day_sent(self, db_session, tmp_path):
        """The meter has a row for its new day: the core refused a second one."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await _told_core(
            world, *_corrected(world, "c", ("out", SINCE, TAKEN_BACK), ("in", LATER, MOVED))
        )
        (sent,) = await procedures(world)
        await _send(world, sent)
        await _sync(world, sent.id)

        await _confirm(world, _choice(world, EAN[0], Choice.IN_PROGRESS, sent_date=D(2026, 10, 1)))

        pending = [row for row in await _core(world) if row[1] == RegulatoryStatus.PENDING_GRD]
        assert len(pending) == 1
        assert len(await procedures(world)) == 2  # the entry's, and the correction's

    @pytest.mark.parametrize("moved", [SINCE - 5 * DAY, NOW.date() + 10 * DAY])
    @pytest.mark.parametrize("answer", [Choice.ACTIVE, Choice.NOT_NOTIFIED])
    async def test_a_member_hears_of_the_new_day_once_it_is_known_to_bring_the_meter_in(
        self, db_session, tmp_path, monkeypatch, answer, moved
    ):
        """The entry's new day is in force before the answer: the meter was
        there already, or it was not. Told once, by the next daily job."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        member = await _member_with_a_user(world)
        comes = max(moved, NOW.date())
        await _told_core(
            world,
            _exit(world, SINCE, reason=TAKEN_BACK, correction="c"),
            _entry(world, moved, reason=MOVED, correction="c", member=member),
        )
        await _posted(world, in_force=True)
        await _job(world, comes)
        assert await notifications_of(world.session, "admin_meter.active") == []

        monkeypatch.setattr(baseline_matrix, "NOW", NOW + (comes - NOW.date()))
        await _confirm(world, _choice(world, EAN[0], answer))
        for days in (1, 2):
            await _job(world, comes + days * DAY)

        told = [comes] if answer == Choice.NOT_NOTIFIED else []
        notices = await notifications_of(world.session, "admin_meter.active")
        assert [n.data["effective_date"] for n in notices] == [day.isoformat() for day in told]

    async def test_ended_without_a_date_ends_before_its_comeback(
        self, db_session, tmp_path, monkeypatch
    ):
        """The comeback has been in force for a week when the answer comes: the
        stay before it does not last to the day of the answer."""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        back = NOW.date()
        await _told_core(world, _entry(world, back))
        await _posted(world, in_force=True)

        monkeypatch.setattr(baseline_matrix, "NOW", NOW + 7 * DAY)
        await _confirm(world, _choice(world, EAN[0], Choice.ENDED))

        rows = {status: (first, last) for _id, status, first, last in await _core(world)}
        assert rows[RegulatoryStatus.ENDED][1] == back - DAY
        assert rows[RegulatoryStatus.ACTIVE] == (back, None)

    async def test_a_meter_deleted_after_its_comeback_was_sent_is_told(self, db_session, tmp_path):
        """It is out already, and to come back: the operator is told it will not."""
        world = await photographed(db_session, tmp_path, "gone", request=False, late=False)
        (sent,) = (await route(world, _entry(world, LATER))).dossiers
        await _send(world, await dossier(world, sent))
        await route(world, _exit(world, NOW.date(), reason="meter_deleted"))

        await _confirm(world, _choice(world, EAN[0], Choice.ENDED))

        assert await _lines(world) == [("meter_removed", NOW.date().isoformat())]

    async def test_a_meter_deleted_once_its_comeback_was_sent_had_come_in(
        self, db_session, tmp_path
    ):
        """Never told in, its exit and its comeback sent: the operator has it
        coming back, and hears of the entry and of the end."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await route(world, _exit(world, LATER))
        await route(world, _entry(world, AFTER))
        await _posted(world, in_force=False)
        await route(world, _exit(world, NOW.date(), reason="meter_deleted"))

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == [
            ("meter_added", None),
            ("meter_removed", NOW.date().isoformat()),
        ]

    async def test_an_installation_added_since_is_no_exit(self, db_session, tmp_path):
        """Sent of the same meter: said active, it is, and nothing ends it. The
        photo's step is an entry: only those are read beside the exits."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        (sent,) = (await route(world, _entry(world, LATER, ean=EAN[1]))).dossiers
        await _send(world, await dossier(world, sent))
        (other,) = await changes(world, sent)
        db_session.add(
            ChangeModel(
                id_community=world.id_community,
                id_sharing_operation=world.operation,
                kind="installation_added",
                subject_type=METER,
                subject_ref=EAN[0],
                payload_json={"ean": EAN[0], "effective_date": LATER.isoformat()},
                procedure_code=other.procedure_code,
                status=int(ChangeStatus.ATTACHED),
                id_dossier=sent,
                detected_at=NOW,
            )
        )
        await db_session.flush()
        period = (await _periods(world))[-1]

        assert await left_since_photo(db_session, period) == {}

    async def test_a_deleted_meter_whose_exit_was_sent_is_not_told(self, db_session, tmp_path):
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        (sent,) = (await route(world, _exit(world, NOW.date(), reason="meter_deleted"))).dossiers
        await _send(world, await dossier(world, sent))

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert await _lines(world) == []


class TestTheDayTheCrmPutRight:
    """An entry the GRD already had, on another day than the photo showed."""

    @pytest.mark.parametrize(
        ("given", "since"),
        [
            (None, SINCE - 5 * DAY),
            (SINCE, SINCE - 5 * DAY),  # the day on the screen when it was opened
            (D(2025, 7, 1), D(2025, 7, 1)),  # the manager's own
        ],
        ids=["none", "the photo's", "another"],
    )
    async def test_is_the_answer_s_unless_the_manager_gives_another(
        self, db_session, tmp_path, given, since
    ):
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        right = known(world, day=SINCE - 5 * DAY, correction="k", previous=SINCE)
        await route(world, right)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=given))

        ((_id, status, first, _last),) = await _core(world)
        assert (status, first) == (RegulatoryStatus.ACTIVE, since)

    async def test_after_the_answer_is_the_one_a_correction_takes_back(self, db_session, tmp_path):
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=SINCE))
        right, moved = SINCE - 5 * DAY, SINCE + 5 * DAY
        await _told_core(world, known(world, day=right, correction="k", previous=SINCE))

        await _told_core(
            world, *_corrected(world, "c", ("out", right, TAKEN_BACK), ("in", moved, MOVED))
        )

        assert await _lines(world) == [
            ("meter_removed", right.isoformat()),
            ("meter_added", moved.isoformat()),
        ]
        (back, _new) = await _waiting(world)
        assert back.payload_json["takes_back"] is not None

    async def test_a_take_back_ends_the_row_of_the_entry_it_takes_back(self, db_session, tmp_path):
        """Not the comeback's, sent since."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE))
        await _told_core(world, _exit(world, LATER), _entry(world, AFTER))
        await _posted(world, in_force=False)
        moved = SINCE + 5 * DAY
        await _told_core(
            world,
            *_corrected(
                world,
                "c",
                ("out", AFTER, TAKEN_BACK),
                ("in", LATER, TAKEN_BACK),
                ("out", SINCE, TAKEN_BACK),
                ("in", moved, MOVED),
                ("out", LATER, MOVED),
                ("in", AFTER, MOVED),
            ),
        )

        (back, _new) = await _waiting(world)
        (photo_entry,) = [c for c in await changes(world) if c.status == ChangeStatus.APPLIED]
        assert back.payload_json["takes_back"] == photo_entry.id
        assert back.payload_json["episode"]["entry"] == photo_entry.id


class TestWhatWaitedInADraft:
    async def _exit_waits(self, world: World) -> int:
        (draft,) = (await route(world, _exit(world, LATER))).dossiers
        return int(draft)

    async def test_the_draft_is_made_again_with_the_entry(self, db_session, tmp_path):
        """Its form is to be generated anew, and it is the procedure that a
        meter coming in asks for."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        draft = await self._exit_waits(world)
        await _generated(world, draft)
        assert (await dossier(world, draft)).variant == "light"

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        assert (await pieces(world, draft))[0].status == ProcedureDocumentStatus.STALE
        assert (await dossier(world, draft)).variant == "full"

    async def test_the_new_day_of_an_entry_never_told_is_an_entry(self, db_session, tmp_path):
        """As when a draft holds the entry the core takes back: both go."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        await _told_core(
            world, *_corrected(world, "c", ("out", SINCE, TAKEN_BACK), ("in", LATER, MOVED))
        )
        (question,) = await asked(world)

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        (entry,) = await _waiting(world)
        assert "corrects" not in entry.payload_json
        await db_session.refresh(question)
        assert question.status == ChangeStatus.CANCELLED
        assert question.payload_json["taken_back"]["answered_by"] == entry.id

    async def test_an_exit_waits_with_the_entry_put_off(self, db_session, tmp_path):
        """The correction of the entry was put off, not the planned exit: the
        entry never told, that exit alone would tell of a meter nobody has."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        draft = await self._exit_waits(world)
        moved = SINCE - 5 * DAY
        await _told_core(
            world,
            *_corrected(
                world,
                "c",
                ("in", LATER, TAKEN_BACK),
                ("out", SINCE, TAKEN_BACK),
                ("in", moved, MOVED),
                ("out", LATER, MOVED),
            ),
        )
        await _put_off(world, await dossier(world, draft), SINCE)
        assert await _lines(world) == [("meter_removed", LATER.isoformat())]

        await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))

        entry, exit_ = await _waiting(world)
        assert [_on(entry), _on(exit_)] == [moved, LATER]
        assert entry.status == exit_.status == int(ChangeStatus.DEFERRED)
        assert exit_.payload_json["deferred"]["waits_with"] == entry.id

    async def test_an_exit_the_request_does_not_take_stays_where_it_is(self, db_session, tmp_path):
        """The operation's request takes its first meters, not those that leave."""
        plugin = _asking_plugin(tmp_path, absorbs=("meter_added",))
        world = await make_world(db_session, plugin=plugin)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        await self._exit_waits(world)

        await _confirm(
            world,
            ChoiceIn(ask_key("FAKE_OPENING", world.operation), Choice.NOT_NOTIFIED),
            ChoiceIn(ask_key("FAKE_ANNOUNCE", None), Choice.ACTIVE),
            _choice(world, EAN[0], Choice.NOT_NOTIFIED),
        )

        assert [(c.kind, c.procedure_code) for c in await _waiting(world)][-2:] == [
            ("meter_removed", "FAKE_CHANGE"),
            ("operation_created", "FAKE_OPENING"),
        ]


async def _generated(world: World, procedure: int) -> None:
    """The procedure's form, generated and reviewed."""
    form = (await pieces(world, procedure))[0]
    held = {"c": world.id_community, "d": form.id}
    version = await world.session.execute(
        text(
            "INSERT INTO document_version (id_community, id_document, version_no, file_ref, stage)"
            " VALUES (:c, :d, 1, 'x/1', 2) RETURNING id"
        ),
        held,
    )
    await world.session.execute(
        text("UPDATE document SET current_version_id = :v WHERE id = :d"),
        {"v": version.scalar_one(), "d": form.id},
    )
    await world.session.execute(
        text(
            "INSERT INTO status_event (id_community, subject_type, subject_id, from_status,"
            " to_status) VALUES (:c, 1, :d, 6, 2)"
        ),
        held,
    )
    world.session.expire_all()


class TestBeforeTheAnswer:
    async def test_nothing_shows(self, db_session, tmp_path):
        """Not in the core, and not in the baseline's own procedure, whatever
        the daily job does."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)
        filed = await route(world, _exit(world, LATER))
        await _sync(world, *filed.to_sync)
        await _job(world, NOW.date())
        task = await baseline_procedure(world)
        assert task is not None
        await _sync(world, task.id)

        assert await _core(world) == []
        (question,) = await asked(world)
        assert "episode" not in question.payload_json  # nor any row pinned for it
        assert task.status == ProcedureStatus.DRAFT
        view = await _procedures(world).procedure(world.id_community, task.id)
        assert view["changes"] == []

    async def test_the_task_is_nobody_s_to_cancel(self, db_session, tmp_path):
        """It holds only what is asked: to the daily job, a draft with nothing in
        it. Its catalogue has no edge to cancel it by (nor has a real one:
        ``tests/regulators/cwape/test_catalogue.py``)."""
        world = await photographed(db_session, tmp_path, "there", request=False, late=False)

        await _job(world, NOW.date())

        task = await baseline_procedure(world)
        assert task is not None and task.status == ProcedureStatus.DRAFT

    async def test_the_question_is_on_the_first_day_of_the_stay(self, db_session):
        """The meter changed hands since, in a record of its own."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=SINCE, end=D(2025, 12, 31))
        await add_meter(world, EAN[0], start=D(2026, 1, 1), member=6)

        await _service(world).baseline(world.id_community)

        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == SINCE.isoformat()


class TestTheBadgesAfterTheAnswer:
    async def test_they_are_right_at_once(self, db_session):
        """An exit filed before the answer waits for its procedure: the row the
        answer writes says so at once, not at the next daily job."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        filed = await route(world, _exit(world, LATER))
        await _sync(world, *filed.to_sync)

        await _confirm(world, _choice(world, EAN[0], Choice.ACTIVE, effective_date=D(2025, 6, 1)))

        ((_id, status, first, _last),) = await _core(world)
        assert (status, first) == (RegulatoryStatus.LEAVING, D(2025, 6, 1))

    async def test_nothing_is_written_while_a_correction_is_midway(self, db_session, monkeypatch):
        """Its last event tells the core, of the answer as well."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _service(world).baseline(world.id_community)
        await route(world, _exit(world, LATER))
        back = _entry(world, LATER, reason="configuration_deleted", correction="c1")
        back.payload["correction_last"] = False
        await route(world, back)

        with monkeypatch.context() as patched:
            patched.setattr(photo, "tidy", _not_now)
            await _confirm(world, _choice(world, EAN[0], Choice.NOT_NOTIFIED))
        assert [row[1] for row in await _core(world)] == [RegulatoryStatus.TO_NOTIFY]

        again = _exit(world, AFTER, correction="c1")
        again.payload["correction_last"] = True
        result = await route(world, again)
        await _sync(world, *result.to_sync)
        assert await _lines(world) == [
            ("meter_added", None),
            ("meter_removed", AFTER.isoformat()),
        ]
