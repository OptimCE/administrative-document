"""engine.effects: what the core shows of each filed subject, on the fake regulator.

One Postgres holds the annexe's schema and the CRM's in tests
(``tests/engine/world.py``); each plan is applied by the real effects port, so
the core's own constraints (the EXCLUDE, the validity CHECK) run on it.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import text

from api.admin.service import AdminService
from engine import effects
from engine.baseline import Choice, ChoiceIn, item_key
from engine.catalogue import response_event
from engine.effects import StepOverride
from engine.filing import context_of_procedure, refile_change
from engine.lifecycle import EffectsNotWrittenError, close_rules, move_to_step, start_rules
from ports.core_effects import EffectConflictError, EpisodeWrite
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.world import (
    EAN,
    NOW,
    World,
    active_changes,
    add_meter,
    changes,
    dossier,
    event,
    make_world,
    meter,
    procedures,
    route,
)

DAY = NOW.date()
ONE = datetime.timedelta(days=1)
LATER = DAY + datetime.timedelta(days=90)  # a second procedure, signed well after the first


# -- helpers -----------------------------------------------------------------------


async def _plan(world: World, *ids: int, **kw) -> list:
    return await effects.plan(
        world.session,
        SqlEngineCrmRead(world.session),
        world.registry,
        world.id_community,
        ids,
        **kw,
    )


async def _sync(world: World, *ids: int, **kw) -> list:
    writes = await _plan(world, *ids, **kw)
    await SqlCoreEffects(world.session).apply(
        world.id_community, writes, audit_payload={"test": "effects"}
    )
    return writes


async def _rows(world: World) -> list[dict]:
    rows = await world.session.execute(
        text(
            "SELECT subject_type, subject_ref, id_dossier_origin, episode_no, regulatory_status, "
            " valid_from, valid_to, regulatory_ref FROM regulatory_link_status "
            "WHERE id_community = :c ORDER BY id"
        ),
        {"c": world.id_community},
    )
    return [dict(row._mapping) for row in rows]


async def _row(world: World, ref: str, *, origin: int | None = None, stay: int = 1) -> dict:
    found = [
        r
        for r in await _rows(world)
        if r["subject_ref"] == ref
        and (origin is None or r["id_dossier_origin"] == origin)
        and r["episode_no"] == stay
    ]
    assert len(found) == 1, found
    return found[0]


def _state(row: dict) -> tuple:
    return (row["regulatory_status"], row["valid_from"], row["valid_to"], row["regulatory_ref"])


async def _written(world: World) -> list[tuple[int, str | None]]:
    """(status, first day) of every episode written to the core, as audited."""
    rows = await world.session.execute(
        text("SELECT payload FROM audit_log WHERE id_community = :c ORDER BY id"),
        {"c": world.id_community},
    )
    return [
        (int(e["regulatory_status"]), e["valid_from"])
        for (payload,) in rows
        for e in (payload or {}).get("episodes") or []
    ]


async def _filed(world: World, core_event) -> DossierModel:
    result = await route(world, core_event)
    assert result.outcome == EventOutcome.ROUTED, result
    return await dossier(world, result.dossiers[0])


async def _step(world: World, procedure: DossierModel, to_step: str, **kw) -> None:
    ctx = await context_of_procedure(world.session, world.plugin, procedure)
    await move_to_step(world.session, ctx, procedure, to_step, day=DAY, **kw)


async def _answer(
    world: World, procedure: DossierModel, code: str, *, day: datetime.date = DAY
) -> None:
    """A response as ``procedures.respond`` records it: its clocks, then its step."""
    ctx = await context_of_procedure(world.session, world.plugin, procedure)
    name = response_event(code)
    await close_rules(world.session, ctx, procedure, name)
    await start_rules(world.session, ctx, procedure, name, anchor=day)
    target = ctx.definition.response_type(code).to_step
    if target:
        await move_to_step(world.session, ctx, procedure, target, day=day)


async def _to_signed(
    world: World, procedure: DossierModel, *, day: datetime.date = DAY
) -> datetime.date:
    """Sent, reviewed when its route has the review, accepted, signed on
    ``day``: the effect date is set. Returns it."""
    await _step(world, procedure, "ready")
    await _step(world, procedure, "sent")
    if procedure.variant == "full":
        await _answer(world, procedure, "review_ack")
    await _answer(world, procedure, "approval")
    await _answer(world, procedure, "signed_return", day=day)
    assert procedure.effective_date is not None
    return procedure.effective_date


async def _in_force(world: World, procedure: DossierModel) -> None:
    """What the effect job does: the core first, then the step."""
    await _sync(
        world,
        procedure.id,
        overrides={procedure.id: StepOverride("in_force", procedure.effective_date)},
    )
    await _step(world, procedure, "in_force", effects_written=True)


def _key(world: World, id_key: int):
    return event(
        world,
        "operation.key_assigned",
        payload={"id_key": id_key, "key_name": f"Clé {id_key}", "start_date": DAY.isoformat()},
    )


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


# -- an addition -------------------------------------------------------------------


class TestAnAddition:
    async def test_once_filed_it_is_to_notify_and_its_row_is_pinned(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))

        await _sync(world, draft.id)

        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == draft.id
        assert _state(row) == (int(RegulatoryStatus.TO_NOTIFY), None, None, str(draft.id))
        (change,) = await changes(world, draft.id)
        assert change.payload_json["episode"] == {"origin": draft.id, "no": 1}

    async def test_it_follows_its_procedure_to_authorised_from_the_effect_date(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        ctx = await context_of_procedure(world.session, world.plugin, procedure)
        seen = []
        await _step(world, procedure, "ready")
        await _step(world, procedure, "sent")
        await _sync(world, procedure.id)
        seen.append(_state(await _row(world, EAN[0]))[:3])
        await _answer(world, procedure, "review_ack")
        await _sync(world, procedure.id)
        seen.append(_state(await _row(world, EAN[0]))[:3])
        await _answer(world, procedure, "approval")
        await _sync(world, procedure.id)
        seen.append(_state(await _row(world, EAN[0]))[:3])
        await _answer(world, procedure, "signed_return")
        await _sync(world, procedure.id)
        seen.append(_state(await _row(world, EAN[0]))[:3])

        effective = ctx.calendar.add_working_days(DAY, 20)
        assert procedure.effective_date == effective
        assert seen == [
            (int(RegulatoryStatus.PENDING_GRD), None, None),
            (int(RegulatoryStatus.PENDING_REGULATOR), None, None),
            (int(RegulatoryStatus.AUTHORIZED), None, None),
            (int(RegulatoryStatus.AUTHORIZED), effective, None),
        ]

    async def test_the_date_the_community_asked_for_wins_when_later(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        later = DAY + datetime.timedelta(days=120)
        procedure.requested_effective_date = later

        assert await _to_signed(world, procedure) == later

    async def test_in_force_it_is_active_from_the_effect_date_and_the_core_keeps_it(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        effective = await _to_signed(world, procedure)

        await _in_force(world, procedure)

        assert _state(await _row(world, EAN[0])) == (
            int(RegulatoryStatus.ACTIVE),
            effective,
            None,
            str(procedure.id),
        )
        (change,) = await changes(world, procedure.id)
        assert change.status == int(ChangeStatus.APPLIED)
        assert await _plan(world, procedure.id) == []

    async def test_it_cannot_go_in_force_before_the_core_has_it(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _to_signed(world, procedure)

        with pytest.raises(EffectsNotWrittenError):
            await _step(world, procedure, "in_force")

    async def test_a_refusal_shows_it_refused(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _step(world, procedure, "ready")
        await _step(world, procedure, "sent")
        await _answer(world, procedure, "review_ack")
        await _sync(world, procedure.id)

        await _answer(world, procedure, "refusal")
        await _sync(world, procedure.id)

        (change,) = await changes(world, procedure.id)
        assert change.status == int(ChangeStatus.REFUSED)
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.REFUSED)

    async def test_a_cancelled_draft_withdraws_it(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _sync(world, draft.id)

        await _step(world, draft, "cancelled")
        await _sync(world, draft.id)

        (change,) = await changes(world, draft.id)
        assert change.status == int(ChangeStatus.EXCLUDED)
        assert change.payload_json["excluded"]["reason"] == "procedure_cancelled"
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.WITHDRAWN)

    async def test_compensated_before_sending_it_is_withdrawn(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _sync(world, draft.id)

        await route(world, meter(world, "operation.meter_removed", EAN[0]))
        await _sync(world, draft.id)

        assert {c.status for c in await changes(world)} == {int(ChangeStatus.CANCELLED)}
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.WITHDRAWN)

    async def test_one_the_core_never_saw_leaves_no_row_once_compensated(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await route(world, meter(world, "operation.meter_removed", EAN[0]))

        assert await _sync(world, draft.id) == []
        assert await _rows(world) == []

    async def test_planning_twice_writes_nothing_the_second_time(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))

        assert len(await _sync(world, draft.id)) == 1
        assert await _sync(world, draft.id) == []

    async def test_a_dry_run_pins_nothing(self, world):
        draft = await _filed(world, meter(world, "operation.meter_added", EAN[0]))

        writes = await _plan(world, draft.id, persist_pins=False)

        assert [w.regulatory_status for w in writes] == [RegulatoryStatus.TO_NOTIFY]
        (change,) = await changes(world, draft.id)
        assert "episode" not in change.payload_json

    async def test_deferred_it_keeps_the_row_of_the_procedure_that_filed_it(self, world):
        first = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _sync(world, first.id)
        (change,) = await changes(world, first.id)
        change.status = int(ChangeStatus.DEFERRED)
        await _step(world, first, "ready")
        await _step(world, first, "sent")

        nxt = await refile_change(
            world.session, world.plugin, change, day=DAY, region_of=lambda _code: 1
        )
        await _sync(world, nxt.id)

        assert nxt.id != first.id
        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == first.id
        assert _state(row) == (int(RegulatoryStatus.TO_NOTIFY), None, None, str(nxt.id))


# -- a removal ---------------------------------------------------------------------


async def _active(world: World, ean: str) -> tuple[DossierModel, datetime.date]:
    procedure = await _filed(world, meter(world, "operation.meter_added", ean))
    effective = await _to_signed(world, procedure)
    await _in_force(world, procedure)
    return procedure, effective


class TestARemoval:
    async def test_it_moves_the_row_of_what_it_removes(self, world):
        added, effective = await _active(world, EAN[0])

        removal = await _filed(world, meter(world, "operation.meter_removed", EAN[0]))
        await _sync(world, removal.id)

        assert removal.id != added.id
        row = await _row(world, EAN[0])
        assert row["id_dossier_origin"] == added.id
        assert _state(row) == (int(RegulatoryStatus.LEAVING), effective, None, str(removal.id))

    async def test_in_force_it_ends_the_day_before_its_effect_date(self, world):
        added, since = await _active(world, EAN[0])
        removal = await _filed(world, meter(world, "operation.meter_removed", EAN[0]))
        leaving = await _to_signed(world, removal, day=LATER)
        await _sync(world, removal.id)
        assert _state(await _row(world, EAN[0]))[:3] == (
            int(RegulatoryStatus.LEAVING),
            since,
            leaving - ONE,
        )

        await _in_force(world, removal)

        assert _state(await _row(world, EAN[0])) == (
            int(RegulatoryStatus.ENDED),
            since,
            leaving - ONE,
            str(removal.id),
        )
        assert await _plan(world, removal.id, added.id) == []

    @pytest.mark.parametrize("outcome", ["cancelled", "refused"])
    async def test_cancelled_or_refused_the_meter_is_back_as_it_was(self, world, outcome):
        added, since = await _active(world, EAN[0])
        removal = await _filed(world, meter(world, "operation.meter_removed", EAN[0]))
        await _sync(world, removal.id)
        if outcome == "refused":
            removal.variant = "full"  # only the review route has a refusal
            await _step(world, removal, "ready")
            await _step(world, removal, "sent")
            await _answer(world, removal, "review_ack")
            await _answer(world, removal, "refusal")
        else:
            await _step(world, removal, "cancelled")

        await _sync(world, removal.id)

        assert _state(await _row(world, EAN[0])) == (
            int(RegulatoryStatus.ACTIVE),
            since,
            None,
            str(added.id),
        )

    async def test_a_meter_the_regulator_refused_has_nothing_to_leave(self, world):
        procedure = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _step(world, procedure, "ready")
        await _step(world, procedure, "sent")
        await _answer(world, procedure, "review_ack")
        await _answer(world, procedure, "refusal")
        await _sync(world, procedure.id)

        removed = await route(world, meter(world, "operation.meter_removed", EAN[0]))

        assert removed.outcome == EventOutcome.ALREADY_REFLECTED
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.REFUSED)


# -- what counts as filed ------------------------------------------------------------


class TestWhatCountsAsFiled:
    async def test_after_a_refusal_the_meter_added_again_is_filed_again(self, world):
        refused = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _step(world, refused, "ready")
        await _step(world, refused, "sent")
        await _answer(world, refused, "review_ack")
        await _answer(world, refused, "refusal")
        await _sync(world, refused.id)

        again = await _filed(world, meter(world, "operation.meter_added", EAN[0]))
        await _sync(world, again.id)

        assert again.id != refused.id
        assert _state(await _row(world, EAN[0], origin=refused.id))[0] == int(
            RegulatoryStatus.REFUSED
        )
        assert _state(await _row(world, EAN[0], origin=again.id))[0] == int(
            RegulatoryStatus.TO_NOTIFY
        )

    async def test_after_its_removal_went_in_force_the_meter_added_again_is_filed(self, world):
        await _active(world, EAN[0])
        removal = await _filed(world, meter(world, "operation.meter_removed", EAN[0]))
        await _to_signed(world, removal)
        await _in_force(world, removal)

        again = await route(world, meter(world, "operation.meter_added", EAN[0]))

        assert again.outcome == EventOutcome.ROUTED


# -- a scheduled change moved to another date --------------------------------------------

FIRST = datetime.date(2026, 12, 1)
MIDDLE = datetime.date(2027, 1, 15)
LAST = datetime.date(2027, 3, 1)
TAKEN_BACK = "configuration_deleted"  # crm-backend's reason for a step it takes back


class TestAChangeMovedToAnotherDate:
    """crm-backend moves a scheduled change by taking back what it announced
    (on the date it announced, reason ``configuration_deleted``), then
    announcing it again (``membershipCorrection``). Each event is filed, then
    the core is told, as the worker does."""

    @staticmethod
    def _entry(world: World, day: datetime.date, reason: str = "configuration"):
        return meter(world, "operation.meter_added", EAN[0], effective=day, reason=reason)

    @staticmethod
    def _exit(world: World, day: datetime.date, reason: str = "configuration"):
        return meter(world, "operation.meter_removed", EAN[0], effective=day, reason=reason)

    @staticmethod
    async def _told(world: World, *events) -> list[EventOutcome]:
        outcomes = []
        for core_event in events:
            result = await route(world, core_event)
            await _sync(world, *result.dossiers)
            outcomes.append(result.outcome)
        return outcomes

    @staticmethod
    async def _standing(world: World) -> list[tuple]:
        """What each procedure not cancelled, nor already in force, holds,
        deferred changes included (marked)."""
        done = (int(ProcedureStatus.CANCELLED), int(ProcedureStatus.IN_FORCE))
        held = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))
        return [
            (
                ProcedureStatus(p.status),
                [
                    (c.kind, c.payload_json["effective_date"])
                    + (("deferred",) if c.status == int(ChangeStatus.DEFERRED) else ())
                    for c in await changes(world, p.id)
                    if c.status in held
                ],
            )
            for p in [await dossier(world, p.id) for p in await procedures(world)]
            if p.status not in done
        ]

    @staticmethod
    async def _defer(world: World, procedure: DossierModel) -> None:
        (change,) = await active_changes(world, procedure.id)
        change.status = int(ChangeStatus.DEFERRED)
        await _sync(world, procedure.id)

    @staticmethod
    async def _confirm(world: World, *choices: ChoiceIn) -> None:
        """The baseline confirmed (the core first); no draft is synced."""
        await AdminService(
            local_session=world.session,
            crm_session=world.session,
            crm_read=SqlEngineCrmRead(world.session),
            effects=SqlCoreEffects(world.session),
            registry=world.registry,
            region_of=lambda _code: 1,
        ).confirm_baseline(world.id_community, list(choices), actor="user-1")

    @staticmethod
    async def _sent(world: World, core_event, *, told: bool = True) -> DossierModel:
        procedure = await _filed(world, core_event)
        await _sync(world, procedure.id)
        await _step(world, procedure, "ready")
        await _step(world, procedure, "sent")
        if told:
            await _sync(world, procedure.id)
        return procedure

    # -- what crm-backend takes back is undone ---------------------------------------

    async def test_a_deferred_entry_is_notified_on_its_new_date(self, world):
        """It is back in the open draft: the deferral was about the old date."""
        draft = await _filed(world, self._entry(world, FIRST))
        await _sync(world, draft.id)
        await self._defer(world, draft)

        await self._told(world, self._exit(world, FIRST, TAKEN_BACK), self._entry(world, MIDDLE))

        assert await self._standing(world) == [
            (ProcedureStatus.DRAFT, [("meter_added", MIDDLE.isoformat())])
        ]
        assert {c.status for c in await changes(world, draft.id)} == {int(ChangeStatus.CANCELLED)}
        assert [_state(r)[0] for r in await _rows(world)] == [
            int(RegulatoryStatus.WITHDRAWN),
            int(RegulatoryStatus.TO_NOTIFY),
        ]

    async def test_a_deferred_entry_taken_back_leaves_nothing(self, world):
        draft = await _filed(world, self._entry(world, FIRST))
        await _sync(world, draft.id)
        await self._defer(world, draft)

        await self._told(world, self._exit(world, FIRST, TAKEN_BACK))

        assert await self._standing(world) == []
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.WITHDRAWN)

    @pytest.mark.parametrize("told", [True, False])
    @pytest.mark.parametrize("announced", ["configuration", TAKEN_BACK])
    async def test_an_entry_already_sent_then_moved_is_notified_moved(self, world, told, announced):
        """The removal that takes it back cannot undo what was sent: the GRD is
        told the meter does not come on the first date, and comes on the new
        one. ``told``: the core read the entry's badge, or its write failed.
        ``announced``: the record edited, or an earlier record deleted (the
        steps after it are announced again as ``configuration_deleted``)."""
        await self._sent(world, self._entry(world, FIRST), told=told)

        await self._told(
            world, self._exit(world, FIRST, TAKEN_BACK), self._entry(world, MIDDLE, announced)
        )

        assert await self._standing(world) == [
            (ProcedureStatus.SENT, [("meter_added", FIRST.isoformat())]),
            (
                ProcedureStatus.DRAFT,
                [("meter_removed", FIRST.isoformat()), ("meter_added", MIDDLE.isoformat())],
            ),
        ]

    @pytest.mark.parametrize("told", [True, False])
    async def test_an_entry_already_sent_removed_and_put_back_the_same_day_stays_alone(
        self, world, told
    ):
        await self._sent(world, self._entry(world, FIRST), told=told)

        await self._told(world, self._exit(world, FIRST), self._entry(world, FIRST))

        assert await self._standing(world) == [
            (ProcedureStatus.SENT, [("meter_added", FIRST.isoformat())])
        ]
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.PENDING_GRD)

    async def test_an_exit_the_core_was_not_told_takes_its_new_date(self, world):
        await _active(world, EAN[0])
        await _filed(world, self._exit(world, FIRST))  # its badge was never written
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.ACTIVE)

        outcomes = [
            (await route(world, e)).outcome
            for e in (self._entry(world, FIRST, TAKEN_BACK), self._exit(world, MIDDLE))
        ]

        assert outcomes == [EventOutcome.ROUTED] * 2
        assert await self._standing(world) == [
            (ProcedureStatus.DRAFT, [("meter_removed", MIDDLE.isoformat())])
        ]

    async def test_a_deferred_exit_is_notified_on_its_new_date(self, world):
        await _active(world, EAN[0])
        draft = await _filed(world, self._exit(world, FIRST))
        await _sync(world, draft.id)
        await self._defer(world, draft)

        await self._told(world, self._entry(world, FIRST, TAKEN_BACK), self._exit(world, MIDDLE))

        assert await self._standing(world) == [
            (ProcedureStatus.DRAFT, [("meter_removed", MIDDLE.isoformat())])
        ]
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.LEAVING)

    @pytest.mark.parametrize("told", [True, False])
    async def test_an_exit_already_sent_then_undone_files_the_entry_again(self, world, told):
        await _active(world, EAN[0])
        await self._sent(world, self._exit(world, FIRST), told=told)

        await self._told(world, self._entry(world, FIRST, TAKEN_BACK))

        assert await self._standing(world) == [
            (ProcedureStatus.SENT, [("meter_removed", FIRST.isoformat())]),
            (ProcedureStatus.DRAFT, [("meter_added", FIRST.isoformat())]),
        ]

    async def test_an_exit_in_a_draft_undone_after_the_baseline_is_confirmed(self, db_session):
        """The baseline's own record of the meter, written at confirmation,
        is not an addition that answers the removal."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        draft = await _filed(world, self._exit(world, FIRST))
        await self._confirm(world)

        outcomes = await self._told(world, self._entry(world, FIRST, TAKEN_BACK))

        assert outcomes == [EventOutcome.ROUTED]
        assert await self._standing(world) == []
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.ACTIVE)

    async def test_an_exit_in_a_draft_moved_after_the_baseline_is_confirmed(self, db_session):
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await _filed(world, self._exit(world, FIRST))
        await self._confirm(world)

        await self._told(world, self._entry(world, FIRST, TAKEN_BACK), self._exit(world, MIDDLE))

        assert await self._standing(world) == [
            (ProcedureStatus.DRAFT, [("meter_removed", MIDDLE.isoformat())])
        ]
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.LEAVING)

    @pytest.mark.parametrize("reason", ["configuration", "meter_deleted"])
    async def test_an_entry_without_a_date_and_a_dated_exit_are_both_told(self, db_session, reason):
        """An addition the baseline filed ("not notified") carries no date: it
        comes before every dated step, and the exit is told after it. Only the
        meter deleted, with its history, undoes it."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        await self._confirm(
            world, ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.NOT_NOTIFIED)
        )
        (filed,) = [c for c in await changes(world) if c.status == int(ChangeStatus.ATTACHED)]
        assert (filed.kind, filed.payload_json["effective_date"]) == ("meter_added", None)

        await self._told(world, self._exit(world, MIDDLE, reason))

        if reason == "meter_deleted":
            assert await self._standing(world) == []
            assert (await dossier(world, filed.id_dossier)).status == ProcedureStatus.CANCELLED
            return
        steps = [("meter_added", None), ("meter_removed", MIDDLE.isoformat())]
        assert await self._standing(world) == [(ProcedureStatus.DRAFT, steps)]

    # -- a move of its own is not a take-back ------------------------------------------

    @pytest.mark.parametrize("deferred", [False, True])
    async def test_a_re_entry_after_an_exit_in_a_draft_is_notified_with_it(self, world, deferred):
        """Out on the first date, back on a later one: the GRD hears of the gap.
        An exit deferred keeps its comeback waiting with it: the draft never
        notifies the comeback without the exit it answers."""
        await _active(world, EAN[0])
        draft = await _filed(world, self._exit(world, FIRST))
        await _sync(world, draft.id)
        if deferred:
            await self._defer(world, draft)

        await self._told(world, self._entry(world, MIDDLE))

        held = ("deferred",) if deferred else ()
        assert await self._standing(world) == [
            (
                ProcedureStatus.DRAFT,
                [
                    ("meter_removed", FIRST.isoformat(), *held),
                    ("meter_added", MIDDLE.isoformat(), *held),
                ],
            )
        ]

    async def test_an_exit_between_a_sent_entry_and_a_re_entry_stays(self, world):
        await self._sent(world, self._entry(world, FIRST))

        await self._told(world, self._exit(world, MIDDLE), self._entry(world, LAST))

        assert await self._standing(world) == [
            (ProcedureStatus.SENT, [("meter_added", FIRST.isoformat())]),
            (
                ProcedureStatus.DRAFT,
                [("meter_removed", MIDDLE.isoformat()), ("meter_added", LAST.isoformat())],
            ),
        ]

    async def test_an_entry_and_a_later_exit_in_one_draft_are_both_notified(self, world):
        await self._told(world, self._entry(world, FIRST), self._exit(world, MIDDLE))

        assert await self._standing(world) == [
            (
                ProcedureStatus.DRAFT,
                [("meter_added", FIRST.isoformat()), ("meter_removed", MIDDLE.isoformat())],
            )
        ]

    async def test_a_deleted_meter_takes_back_its_entry_in_a_draft(self, world):
        await self._told(world, self._entry(world, FIRST), self._exit(world, DAY, "meter_deleted"))

        assert await self._standing(world) == []

    # -- what the core then reads, and what is still skipped -----------------------------

    async def test_a_removal_sent_before_the_baseline_leaves_the_comeback_its_own_row(
        self, db_session
    ):
        """The removal found no row to move: the row of the addition that
        answers it is not one, from its sending to its entry in force."""
        world = await make_world(db_session)
        await add_meter(world, EAN[0])  # on the photo, the baseline not confirmed
        removal = await _filed(world, self._exit(world, FIRST))
        await _to_signed(world, removal)
        back = await _filed(world, self._entry(world, MIDDLE))
        await _sync(world, removal.id, back.id)
        await _step(world, back, "ready")
        await _step(world, back, "sent")
        await _sync(world, removal.id, back.id)
        assert _state(await _row(world, EAN[0]))[0] == int(RegulatoryStatus.PENDING_GRD)
        await _answer(world, back, "review_ack")
        await _answer(world, back, "approval")
        await _answer(world, back, "signed_return", day=LATER)

        await _in_force(world, removal)
        await _in_force(world, back)

        assert _state(await _row(world, EAN[0])) == (
            int(RegulatoryStatus.ACTIVE),
            back.effective_date,
            None,
            str(back.id),
        )

    async def test_a_duplicate_after_the_comeback_went_in_force_is_still_skipped(self, world):
        await _active(world, EAN[0])
        await self._sent(world, self._exit(world, FIRST))
        back = await _filed(world, self._entry(world, MIDDLE))
        effective = await _to_signed(world, back, day=LATER)
        await _in_force(world, back)

        # On a day the core has it active: only the removal could let it through.
        again = await route(world, self._entry(world, effective))

        assert again.outcome == EventOutcome.ALREADY_REFLECTED


# -- keys ------------------------------------------------------------------------------


class TestAKey:
    async def test_taking_effect_it_ends_the_previous_key(self, world):
        first = await _filed(world, _key(world, 11))
        first_since = await _to_signed(world, first)
        await _in_force(world, first)

        second = await _filed(world, _key(world, 12))
        effective = await _to_signed(world, second, day=LATER)
        await _sync(world, second.id)
        assert _state(await _row(world, "11"))[0] == int(
            RegulatoryStatus.ACTIVE
        )  # until it takes effect

        await _in_force(world, second)

        assert _state(await _row(world, "12")) == (
            int(RegulatoryStatus.ACTIVE),
            effective,
            None,
            str(second.id),
        )
        assert _state(await _row(world, "11")) == (
            int(RegulatoryStatus.ENDED),
            first_since,
            effective - ONE,
            str(second.id),
        )

    async def test_a_refused_key_leaves_the_previous_one_active(self, world):
        first = await _filed(world, _key(world, 11))
        await _to_signed(world, first)
        await _in_force(world, first)
        second = await _filed(world, _key(world, 12))
        second.variant = "full"
        await _step(world, second, "ready")
        await _step(world, second, "sent")
        await _answer(world, second, "review_ack")
        await _sync(world, second.id)

        await _answer(world, second, "refusal")
        await _sync(world, second.id)

        assert _state(await _row(world, "12"))[0] == int(RegulatoryStatus.REFUSED)
        assert _state(await _row(world, "11"))[0] == int(RegulatoryStatus.ACTIVE)

    async def test_a_later_key_in_the_same_draft_replaces_the_earlier(self, world):
        draft = await _filed(world, _key(world, 11))
        await _sync(world, draft.id)

        again = await _filed(world, _key(world, 12))
        await _sync(world, draft.id)

        assert again.id == draft.id
        older, newer = await changes(world, draft.id)
        assert older.status == int(ChangeStatus.CANCELLED)
        assert older.payload_json["superseded_by"] == newer.id
        assert _state(await _row(world, "11"))[0] == int(RegulatoryStatus.WITHDRAWN)
        assert _state(await _row(world, "12"))[0] == int(RegulatoryStatus.TO_NOTIFY)
        assert draft.status == int(ProcedureStatus.DRAFT)


# -- the starting state and the core's constraint ------------------------------------


class TestTheStartingState:
    async def test_a_removal_moves_the_row_the_baseline_confirmed(self, world):
        await add_meter(world, EAN[0])
        service = AdminService(
            local_session=world.session,
            crm_session=world.session,
            crm_read=SqlEngineCrmRead(world.session),
            effects=SqlCoreEffects(world.session),
            registry=world.registry,
            region_of=lambda _code: 1,
        )
        await service.confirm_baseline(world.id_community, [], actor="user-1")
        confirmed = await _row(world, EAN[0])
        assert confirmed["regulatory_status"] == int(RegulatoryStatus.ACTIVE)

        removal = await _filed(world, meter(world, "operation.meter_removed", EAN[0]))
        await _sync(world, removal.id)
        leaving = await _row(world, EAN[0])
        await _step(world, removal, "cancelled")
        await _sync(world, removal.id)

        assert leaving["id_dossier_origin"] == confirmed["id_dossier_origin"]
        assert _state(leaving)[0] == int(RegulatoryStatus.LEAVING)
        assert _state(leaving)[3] == str(removal.id)
        assert _state(await _row(world, EAN[0])) == _state(confirmed)


class TestTheCoresConstraint:
    def _write(
        self, world: World, operation: int, origin: int, status: RegulatoryStatus
    ) -> EpisodeWrite:
        return EpisodeWrite(
            id_sharing_operation=operation,
            subject_type=1,
            subject_ref=EAN[0],
            id_dossier_origin=origin,
            regulatory_status=status,
            valid_from=DAY if status == RegulatoryStatus.ACTIVE else None,
        )

    async def test_a_meter_leaving_one_operation_for_another_in_one_write(self, world):
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Sud"
        )
        port = SqlCoreEffects(world.session)
        await port.apply(
            world.id_community,
            [self._write(world, world.operation, 1, RegulatoryStatus.ACTIVE)],
            audit_payload={},
        )

        # the entry listed first: the exit still goes first
        await port.apply(
            world.id_community,
            [
                self._write(world, other, 2, RegulatoryStatus.PENDING_GRD),
                self._write(world, world.operation, 1, RegulatoryStatus.LEAVING),
            ],
            audit_payload={},
        )

        assert [r["regulatory_status"] for r in await _rows(world)] == [
            int(RegulatoryStatus.LEAVING),
            int(RegulatoryStatus.PENDING_GRD),
        ]

    @staticmethod
    def _dated(
        world: World,
        origin: int,
        status: RegulatoryStatus,
        start: datetime.date | None,
        end: datetime.date | None,
        ean: str = EAN[0],
    ) -> EpisodeWrite:
        return EpisodeWrite(
            id_sharing_operation=world.operation,
            subject_type=1,
            subject_ref=ean,
            id_dossier_origin=origin,
            regulatory_status=status,
            valid_from=start,
            valid_to=end,
        )

    async def test_three_rows_of_one_meter_written_in_the_order_the_constraint_takes(self, world):
        """A pending row (no dates: every day) turning authorised from its day,
        beside two rows of the meter turning authorised before and after it:
        listed in any order, the pending one must go first. Checked against
        the core's own EXCLUDE (the port's check and the constraint)."""
        d1, d2, d3 = DAY + 30 * ONE, DAY + 60 * ONE, DAY + 90 * ONE
        port = SqlCoreEffects(world.session)
        await port.apply(
            world.id_community,
            [
                self._dated(world, 1, RegulatoryStatus.LEAVING, d1, d2 - ONE),
                self._dated(world, 2, RegulatoryStatus.PENDING_GRD, None, None),
                self._dated(world, 3, RegulatoryStatus.TO_NOTIFY, None, None),
            ],
            audit_payload={},
        )

        await effects.push(
            world.session,
            port,
            world.id_community,
            [
                self._dated(world, 1, RegulatoryStatus.AUTHORIZED, d1, d2 - ONE),
                self._dated(world, 3, RegulatoryStatus.AUTHORIZED, d3, None),
                self._dated(world, 2, RegulatoryStatus.AUTHORIZED, d2, d3 - ONE),
            ],
            audit_payload={},
        )

        assert sorted(
            (r["id_dossier_origin"], r["regulatory_status"], r["valid_from"], r["valid_to"])
            for r in await _rows(world)
        ) == [
            (1, int(RegulatoryStatus.AUTHORIZED), d1, d2 - ONE),
            (2, int(RegulatoryStatus.AUTHORIZED), d2, d3 - ONE),
            (3, int(RegulatoryStatus.AUTHORIZED), d3, None),
        ]

    async def test_a_refusal_in_the_middle_of_a_batch_writes_nothing(self, world):
        """The first guarded write goes, a later one no order lets through: the
        batch is refused, every EAN that could not go named, and nothing of it
        is left in the core (the untracked write before it neither)."""
        d1 = DAY + 30 * ONE
        port = SqlCoreEffects(world.session)
        await port.apply(
            world.id_community,
            [
                self._dated(world, 1, RegulatoryStatus.ACTIVE, d1, None),
                self._dated(world, 5, RegulatoryStatus.ACTIVE, d1, None, ean=EAN[1]),
            ],
            audit_payload={},
        )
        await world.session.commit()
        before = await _rows(world)

        with pytest.raises(EffectConflictError) as refused:
            await effects.push(
                world.session,
                port,
                world.id_community,
                [
                    self._dated(world, 4, RegulatoryStatus.ENDED, d1 - 20 * ONE, d1 - 11 * ONE),
                    self._dated(world, 2, RegulatoryStatus.AUTHORIZED, d1 - 10 * ONE, d1 - ONE),
                    self._dated(world, 3, RegulatoryStatus.AUTHORIZED, d1 + 5 * ONE, None),
                    self._dated(world, 6, RegulatoryStatus.PENDING_GRD, None, None, ean=EAN[1]),
                ],
                audit_payload={},
            )

        assert refused.value.subjects == sorted([EAN[0], EAN[1]])
        assert await _rows(world) == before

    async def test_pending_in_a_second_operation_while_active_in_the_first_is_refused(self, world):
        other = await create_sharing_operation(
            world.session, id_community=world.id_community, name="Op Sud"
        )
        port = SqlCoreEffects(world.session)
        await port.apply(
            world.id_community,
            [self._write(world, world.operation, 1, RegulatoryStatus.ACTIVE)],
            audit_payload={},
        )

        with pytest.raises(EffectConflictError) as refused:
            await port.apply(
                world.id_community,
                [self._write(world, other, 2, RegulatoryStatus.PENDING_GRD)],
                audit_payload={},
            )
        assert refused.value.subjects == [EAN[0]]
