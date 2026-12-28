"""engine.known_entry: a meter the GRD already authorises, recorded on its past
date, and the correction of the day an active one entered."""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any

from sqlalchemy import select

from api.admin.service import AdminService
from engine.baseline import Choice, ChoiceIn, item_key
from engine.contracts import build_registry
from engine.effects import sync, tracked_dossiers, untold_late_entries
from engine.routing import DuplicateEventError
from ports.core_effects import EffectConflictError
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.test_effects import _filed, _in_force, _row, _rows, _to_signed
from tests.engine.world import (
    EAN,
    NOW,
    World,
    active_changes,
    add_meter,
    asked,
    changes,
    dossier,
    make_world,
    meter,
    pieces,
    procedures,
    route,
    set_subscription,
)

D = datetime.date
DAY = NOW.date()
START = D(2025, 3, 1)
EARLIER = D(2025, 1, 15)


def known(
    world: World,
    ean: str = EAN[0],
    day: datetime.date = START,
    *,
    correction: str | None = None,
    previous: datetime.date | None = None,
    operation: int | None = None,
    **kw: Any,
):
    """``operation.meter_added`` as crm-backend sends it for a meter already
    authorised: its entry, or (``correction``) the correction of its day."""
    added = meter(world, "operation.meter_added", ean, effective=day, **kw)
    extra: dict[str, Any] = {"already_authorised": True}
    if correction is not None:
        extra["correction_id"] = correction
    if previous is not None:
        extra["previous_effective_date"] = previous.isoformat()
    if operation is not None:
        extra["id_sharing_operation"] = operation
        added = dataclasses.replace(added, aggregate_id=str(operation))
    return dataclasses.replace(added, payload={**added.payload, **extra})


async def filed(world: World, core_event) -> DossierModel:
    """Routed, then synced, as the worker does."""
    procedure = await _filed(world, core_event)
    await synced(world, procedure.id)
    return procedure


async def synced(world: World, *ids: int, effects=None) -> bool:
    return await sync(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        effects or SqlCoreEffects(world.session),
        world.registry,
        world.id_community,
        ids,
        now=NOW,
    )


async def confirm(world: World, *choices: ChoiceIn) -> None:
    service = AdminService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )
    await service.confirm_baseline(world.id_community, list(choices), actor="admin")


def shown(row: dict) -> tuple:
    return (row["regulatory_status"], row["valid_from"], row["valid_to"])


ACTIVE = RegulatoryStatus.ACTIVE


class TestAKnownEntry:
    async def test_is_active_from_its_day_and_prepares_nothing(self, db_session):
        world = await make_world(db_session)

        procedure = await filed(world, known(world))

        assert await procedures(world) == []  # nothing to notify
        assert (procedure.status, procedure.step) == (ProcedureStatus.IN_FORCE, "in_force")
        assert procedure.metadata_json == {"known_entries": True}
        assert await pieces(world, procedure.id) == []
        (entry,) = await changes(world, procedure.id)
        assert (entry.kind, entry.status) == ("meter_added", ChangeStatus.APPLIED)
        assert shown(await _row(world, EAN[0])) == (ACTIVE, START, None)

    async def test_tells_no_member_and_is_done_once_written(self, db_session):
        world = await make_world(db_session)
        await filed(world, known(world))
        assert await untold_late_entries(world.session, world.id_community) == []
        assert await tracked_dossiers(world.session, world.id_community) == []

    async def test_every_meter_joins_the_same_procedure(self, db_session):
        world = await make_world(db_session)
        first = await filed(world, known(world))
        second = await filed(world, known(world, EAN[1], D(2025, 6, 1)))
        assert second.id == first.id
        assert shown(await _row(world, EAN[1])) == (ACTIVE, D(2025, 6, 1), None)

    async def test_without_the_mark_a_past_date_is_notified_as_ever(self, db_session):
        world = await make_world(db_session)
        draft = await filed(world, meter(world, "operation.meter_added", EAN[0], effective=START))
        assert draft.status == ProcedureStatus.DRAFT
        assert (await _row(world, EAN[0]))["regulatory_status"] == RegulatoryStatus.TO_NOTIFY

    async def test_replayed_is_a_duplicate(self, db_session):
        world = await make_world(db_session)
        added = known(world)
        await filed(world, added)
        try:
            await route(world, added)
        except DuplicateEventError:
            pass
        else:
            raise AssertionError("processed twice")
        assert len(await changes(world)) == 1

    async def test_module_off_records_nothing(self, db_session):
        world = await make_world(db_session, active=False)
        assert (await route(world, known(world))).outcome == EventOutcome.MODULE_DISABLED
        assert await changes(world) == []

    async def test_no_plugin_records_nothing(self, db_session):
        world = await make_world(db_session)
        world.registry = build_registry([])
        result = await route(world, known(world))
        assert result.outcome == EventOutcome.REGULATOR_NOT_SUPPORTED

    async def test_the_core_refusing_it_is_tried_again(self, db_session):
        class Refusing(SqlCoreEffects):
            async def apply(self, *args, **kw):
                raise EffectConflictError([])

        world = await make_world(db_session)
        result = await route(world, known(world))
        assert not await synced(world, *result.dossiers, effects=Refusing(world.session))
        assert await _rows(world) == []

        due = await tracked_dossiers(world.session, world.id_community)
        assert due == list(result.dossiers)
        assert await synced(world, *due)
        assert shown(await _row(world, EAN[0])) == (ACTIVE, START, None)
        assert await tracked_dossiers(world.session, world.id_community) == []


class TestWhileAProcedureCarriesTheMeter:
    async def test_an_entry_already_in_a_draft_stays_there(self, db_session):
        world = await make_world(db_session)
        draft = await filed(world, meter(world, "operation.meter_added", EAN[0]))
        assert (await route(world, known(world))).outcome == EventOutcome.ALREADY_REFLECTED
        assert [c.id_dossier for c in await changes(world)] == [draft.id]

    async def test_an_exit_in_a_draft_is_followed_by_the_comeback(self, db_session):
        world = await make_world(db_session)
        await filed(world, known(world))
        draft = await filed(
            world, meter(world, "operation.meter_removed", EAN[0], effective=D(2026, 9, 1))
        )
        back = await filed(world, known(world, day=D(2026, 10, 1)))
        assert back.id == draft.id
        assert [c.kind for c in await active_changes(world, draft.id)] == [
            "meter_removed",
            "meter_added",
        ]


class TestTheMeterLeavesThenComesBack:
    async def test_its_exit_is_notified_and_ends_the_row(self, db_session):
        world = await make_world(db_session)
        entry = await filed(world, known(world))
        leaving = await filed(world, meter(world, "operation.meter_removed", EAN[0]))
        assert leaving.status == ProcedureStatus.DRAFT
        assert shown(await _row(world, EAN[0])) == (RegulatoryStatus.LEAVING, START, None)

        effective = await _to_signed(world, leaving)
        await _in_force(world, leaving)

        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == entry.id
        assert (row["valid_from"], row["valid_to"]) == (
            START,
            effective - datetime.timedelta(days=1),
        )

    async def test_back_and_already_authorised_it_gets_a_row_of_its_own(self, db_session):
        world = await make_world(db_session)
        entry = await filed(world, known(world))
        leaving = await filed(world, meter(world, "operation.meter_removed", EAN[0]))
        effective = await _to_signed(world, leaving)
        await _in_force(world, leaving)

        again = await filed(world, known(world, day=effective))

        assert again.id != entry.id
        before = await _row(world, EAN[0], origin=entry.id)
        assert before["valid_to"] == effective - datetime.timedelta(days=1)
        # The entry is planned for today: authorised until its day, then active.
        assert (await _row(world, EAN[0], origin=again.id))["valid_from"] == effective
        # The next meter joins the first procedure again.
        assert (await filed(world, known(world, EAN[1]))).id == entry.id

    async def test_from_another_operation_whose_exit_stays_to_notify(self, db_session):
        world = await make_world(db_session)
        entry = await filed(world, known(world))
        other = await create_sharing_operation(
            db_session, id_community=world.id_community, name="Op Nord"
        )
        moved = D(2026, 6, 1)
        leaving = await filed(
            world, meter(world, "operation.meter_removed", EAN[0], effective=moved)
        )
        arrived = await filed(world, known(world, day=moved, operation=other))

        assert leaving.status == ProcedureStatus.DRAFT
        assert arrived.id != entry.id  # one row per procedure and meter
        assert (await _row(world, EAN[0], origin=entry.id))[
            "regulatory_status"
        ] == RegulatoryStatus.LEAVING
        assert shown(await _row(world, EAN[0], origin=arrived.id)) == (ACTIVE, moved, None)


class TestTheBaseline:
    async def test_a_meter_on_the_photo_awaits_its_confirmation(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=START)
        assert (await route(world, known(world))).outcome == EventOutcome.ALREADY_REFLECTED
        correction = known(world, day=EARLIER, correction="c1", previous=START)
        assert (await route(world, correction)).outcome == EventOutcome.ALREADY_REFLECTED
        assert await changes(world) == []
        (question,) = await asked(world)
        assert question.payload_json["photo_day"] == EARLIER.isoformat()

    async def test_a_meter_that_left_since_the_photo_is_recorded(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=START)
        leaving = await filed(world, meter(world, "operation.meter_removed", EAN[0]))
        effective = await _to_signed(world, leaving)
        await _in_force(world, leaving)

        back = await route(world, known(world, day=effective))

        assert back.outcome == EventOutcome.ROUTED
        assert (await dossier(world, back.dossiers[0])).metadata_json == {"known_entries": True}

    async def test_the_day_of_a_confirmed_meter_is_corrected_on_its_row(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0], start=START)
        await route(world, known(world))  # takes the photo
        key = item_key(1, world.operation, EAN[0])
        await confirm(world, ChoiceIn(key, Choice.ACTIVE, effective_date=START))
        (record,) = [c for c in await changes(world) if c.subject_ref == EAN[0]]

        await filed(world, known(world, day=EARLIER, correction="c1", previous=START))

        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == record.id_dossier
        assert shown(row) == (ACTIVE, EARLIER, None)


class TestACorrectedDay:
    async def test_moves_the_row_and_files_nothing(self, db_session):
        world = await make_world(db_session)
        procedure = await filed(world, known(world))

        for day, previous in ((EARLIER, START), (D(2025, 5, 1), EARLIER)):
            corrected = await filed(
                world, known(world, day=day, correction=f"c-{day}", previous=previous)
            )
            assert corrected.id == procedure.id
            assert shown(await _row(world, EAN[0])) == (ACTIVE, day, None)

        assert len(await changes(world)) == 1
        assert await procedures(world) == []

    async def test_of_an_entry_a_procedure_put_in_force(self, db_session):
        world = await make_world(db_session)
        entered = D(2026, 6, 1)
        added = meter(world, "operation.meter_added", EAN[0], effective=entered)
        procedure = await filed(world, added)
        await _to_signed(world, procedure, day=DAY - datetime.timedelta(days=60))
        await _in_force(world, procedure)
        held = await _row(world, EAN[0])

        await filed(world, known(world, day=START, correction="c1", previous=entered))

        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == held["id_dossier_origin"]
        assert shown(row) == (ACTIVE, START, None)
        # Told when it went in force: not a second time.
        assert await untold_late_entries(world.session, world.id_community) == []

    async def test_leaves_the_notice_a_member_still_awaits(self, db_session):
        """An entry in force on its own later day, whose member the next daily
        job tells: corrected before that, the notice still goes out."""
        world = await make_world(db_session)
        procedure = await filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _to_signed(world, procedure, day=DAY - datetime.timedelta(days=60))
        await _in_force(world, procedure)
        (entry,) = await changes(world, procedure.id)
        assert "late_effect" in entry.payload_json

        await filed(world, known(world, day=START, correction="c1", previous=DAY))

        assert await untold_late_entries(world.session, world.id_community) == [entry.id]

    async def test_names_the_entry_among_several(self, db_session):
        world = await make_world(db_session)
        first = await filed(world, known(world))
        leaving = await filed(world, meter(world, "operation.meter_removed", EAN[0]))
        effective = await _to_signed(world, leaving)
        await _in_force(world, leaving)
        second = await filed(world, known(world, day=effective))

        await filed(world, known(world, day=EARLIER, correction="c1", previous=START))

        days = {
            c.id_dossier: c.payload_json["effective_date"]
            for c in await changes(world)
            if c.kind == "meter_added"
        }
        assert days == {first.id: EARLIER.isoformat(), second.id: effective.isoformat()}

    async def test_of_a_meter_nothing_here_knows_records_it(self, db_session):
        world = await make_world(db_session)
        await filed(world, known(world, correction="c1", previous=D(2025, 4, 1)))
        assert shown(await _row(world, EAN[0])) == (ACTIVE, START, None)


class TestTheModuleOffAndOnAgain:
    async def test_a_known_entry_is_not_listed_again(self, db_session):
        world = await make_world(db_session)
        await filed(world, known(world))
        await add_meter(world, EAN[0], start=START)
        off, on = NOW + datetime.timedelta(hours=1), NOW + datetime.timedelta(hours=2)
        await set_subscription(world, active=False, at=off)
        await route(world, known(world, EAN[1], at=off))
        await set_subscription(world, active=True, at=on)
        await route(world, known(world, EAN[2], at=on + datetime.timedelta(minutes=1)))

        rows = await db_session.scalars(
            select(DossierModel).where(DossierModel.metadata_json.op("?")("known_entries"))
        )
        assert len(list(rows)) == 1
        assert shown(await _row(world, EAN[0])) == (ACTIVE, START, None)
