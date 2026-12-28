"""The neighbouring defects of the draft-removal fix, on the fake regulator:
two moves of one meter in one procedure, the corrective draft of a move
already sent, a deferral kept through a move, a comeback that waits with its
exit, an inverse held by another procedure, the baseline and a removal sent or
in force before it, and what the routing reads of rows stranded on a closed
procedure.

Each test files the core's events as the worker does (``route``), tells the
core as ``engine.effects.sync`` would (``_sync``, on a given day), and asserts
what the procedures hold and what the core shows."""

from __future__ import annotations

import dataclasses
import datetime
import uuid
from collections.abc import Sequence

import pytest

from api.admin.service import AdminService
from engine import effects
from engine.baseline import Choice, ChoiceIn, item_key
from engine.events import BRUSSELS, CoreEvent
from engine.filing import context_of_procedure
from engine.lifecycle import move_to_step
from engine.routing import DuplicateEventError
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.engine.test_effects import _answer, _row, _rows, _state, _to_signed, _written
from tests.engine.world import (
    EAN,
    NOW,
    UTC,
    World,
    add_meter,
    changes,
    dossier,
    make_world,
    meter,
    procedures,
    route,
)

DAY = NOW.date()
ONE = datetime.timedelta(days=1)
LATER = DAY + datetime.timedelta(days=90)  # a second procedure, signed well after the first
TAKEN_BACK = "configuration_deleted"  # crm-backend's reason for a step it takes back

ACTIVE = int(RegulatoryStatus.ACTIVE)
AUTHORIZED = int(RegulatoryStatus.AUTHORIZED)
ENDED = int(RegulatoryStatus.ENDED)
LEAVING = int(RegulatoryStatus.LEAVING)
PENDING = int(RegulatoryStatus.PENDING_GRD)
TO_NOTIFY = int(RegulatoryStatus.TO_NOTIFY)
WITHDRAWN = int(RegulatoryStatus.WITHDRAWN)


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


# -- helpers -----------------------------------------------------------------------


def _entry(
    world: World,
    day: datetime.date,
    *,
    reason: str = "configuration",
    correction: str | None = None,
    at: datetime.datetime = NOW,
    ean: str = EAN[0],
    member: int = 5,
) -> CoreEvent:
    return _corrected(
        meter(
            world,
            "operation.meter_added",
            ean,
            effective=day,
            reason=reason,
            at=at,
            member=member,
        ),
        correction,
    )


def _exit(
    world: World,
    day: datetime.date,
    *,
    reason: str = "configuration",
    correction: str | None = None,
    at: datetime.datetime = NOW,
    ean: str = EAN[0],
    member: int = 5,
) -> CoreEvent:
    return _corrected(
        meter(
            world,
            "operation.meter_removed",
            ean,
            effective=day,
            reason=reason,
            at=at,
            member=member,
        ),
        correction,
    )


def _corrected(core_event: CoreEvent, correction: str | None) -> CoreEvent:
    """crm-backend's ``correction_id``: the same on every event of one
    correction (the steps taken back, then announced again)."""
    if correction is None:
        return core_event
    return dataclasses.replace(
        core_event, payload={**core_event.payload, "correction_id": correction}
    )


def _moved(
    world: World,
    *,
    kind: str,
    was: datetime.date,
    now_on: datetime.date,
    correction: str | None,
) -> list[CoreEvent]:
    """What crm-backend emits when it moves an announced step: the step taken
    back on the date it announced, then the step announced again."""
    take_back, again = (_exit, _entry) if kind == "entry" else (_entry, _exit)
    return [
        take_back(world, was, reason=TAKEN_BACK, correction=correction),
        again(world, now_on, correction=correction),
    ]


async def _plan(world: World, *ids: int, on: datetime.date, **kw) -> list:
    return await effects.plan(
        world.session,
        SqlEngineCrmRead(world.session),
        world.registry,
        world.id_community,
        ids,
        on=on,
        **kw,
    )


def _morning(day: datetime.date) -> datetime.datetime:
    """06:00 in Brussels on ``day``: when the daily job runs."""
    return datetime.datetime.combine(day, datetime.time(6), tzinfo=BRUSSELS)


async def _sync(world: World, *ids: int, on: datetime.date = DAY) -> None:
    """``engine.effects.sync`` on ``on``, as the worker and the daily job call
    it: the plan, the core, then the late changes settled."""
    synced = await effects.sync(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        world.id_community,
        ids,
        now=_morning(on),
    )
    assert synced, [d.effect_error_json for d in await procedures(world)]


def _flagged(events: Sequence[CoreEvent]) -> list[CoreEvent]:
    """The events with crm-backend's ``correction_last``: on each event of a
    correction, true on its last one in the operation."""
    last: dict[tuple, int] = {}
    for i, core_event in enumerate(events):
        payload = core_event.payload
        last[payload.get("correction_id"), payload.get("id_sharing_operation")] = i
    return [
        dataclasses.replace(
            core_event, payload={**core_event.payload, "correction_last": i in last.values()}
        )
        if core_event.payload.get("correction_id")
        else core_event
        for i, core_event in enumerate(events)
    ]


async def _told(
    world: World, *events: CoreEvent, notes: list | None = None, flagged: bool = True
) -> list:
    """Each event filed, then the core told, as the worker does. Returns the
    outcomes. ``flagged=False``: a crm-backend without ``correction_last``."""
    outcomes = []
    for core_event in _flagged(events) if flagged else events:
        result = await route(world, core_event)
        if notes is not None:
            notes.extend(result.notes)
        if result.to_sync:
            await _sync(world, *result.to_sync)
        outcomes.append(result.outcome)
    return outcomes


async def _step(world: World, procedure: DossierModel, to_step: str, **kw) -> None:
    ctx = await context_of_procedure(world.session, world.plugin, procedure)
    await move_to_step(world.session, ctx, procedure, to_step, day=DAY, **kw)


async def _send(world: World, procedure: DossierModel) -> None:
    await _step(world, procedure, "ready")
    await _step(world, procedure, "sent")


async def _in_force(world: World, procedure: DossierModel, *, on: datetime.date) -> None:
    """``engine.effects.go_in_force`` on ``on``, as the effect job calls it:
    the core first, then the step."""
    procedure = await dossier(world, procedure.id)
    assert procedure.effective_date is not None
    refused = await effects.go_in_force(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        procedure.id,
        effective_date=procedure.effective_date,
        now=_morning(on),
    )
    assert refused == []


async def _filed(world: World, *events: CoreEvent) -> DossierModel:
    last = None
    for core_event in events:
        result = await route(world, core_event)
        assert result.outcome == EventOutcome.ROUTED, result
        await _sync(world, *result.dossiers)
        last = result
    assert last is not None
    return await dossier(world, last.dossiers[0])


async def _standing(world: World) -> list[tuple]:
    """What each procedure not cancelled holds, deferred changes marked:
    (family, status, [(kind, date[, "deferred"])])."""
    held = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED), int(ChangeStatus.APPLIED))
    return [
        (
            p.family,
            ProcedureStatus(p.status),
            [
                (c.kind, c.payload_json.get("effective_date"))
                + (("deferred",) if c.status == int(ChangeStatus.DEFERRED) else ())
                for c in await changes(world, p.id)
                if c.status in held
            ],
        )
        for p in [await dossier(world, p.id) for p in await procedures(world)]
        if p.status != int(ProcedureStatus.CANCELLED)
    ]


async def _defer(
    world: World, procedure: DossierModel, *, kind: str | None = None, ean: str = EAN[0]
) -> ChangeModel:
    """« Reporter », as ``procedures.defer_change`` does: the meter's change in
    the draft (of ``kind`` when it holds several)."""
    (change,) = [
        c
        for c in await changes(world, procedure.id)
        if c.subject_ref == ean
        and c.status == int(ChangeStatus.ATTACHED)
        and (kind is None or c.kind == kind)
    ]
    change.status = int(ChangeStatus.DEFERRED)
    change.payload_json = {
        **change.payload_json,
        "deferred": {"by": "manager-1", "at": "2026-11-03T10:00:00+00:00"},
    }
    await world.session.flush()
    await _sync(world, procedure.id)
    return change


async def _active(world: World, ean: str = EAN[0]) -> DossierModel:
    """The meter active in the core: added, signed, in force."""
    procedure = await _filed(world, _entry(world, DAY, ean=ean))
    effective = await _to_signed(world, procedure)
    await _in_force(world, procedure, on=effective)
    return procedure


async def _baseline_service(world: World) -> AdminService:
    return AdminService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )


def _origin_row(rows: list[dict], origin: int) -> tuple:
    (row,) = [r for r in rows if r["id_dossier_origin"] == origin]
    return _state(row)


async def _waits(world: World, first: datetime.date, last: datetime.date | None) -> None:
    """The CRM's own record of the meter's days, waiting for the GRD."""
    await add_meter(world, EAN[0], start=first, end=last, status=3)


# -- 7. two moves of one meter in one procedure --------------------------------------


class TestTwoMovesInOneProcedure:
    """An entry and a later exit of one meter, filed and sent together. The
    exit moves the entry's own row; each takes effect on its own day, never
    before the procedure's effect date."""

    async def test_after_the_effect_date_each_takes_effect_on_its_day(self, world):
        await _waits(world, DAY + 35 * ONE, DAY + 48 * ONE)
        procedure = await _filed(world, _entry(world, DAY + 35 * ONE))
        await _filed(world, _exit(world, DAY + 49 * ONE))
        assert _state(await _row(world, EAN[0]))[0] == TO_NOTIFY
        effective = await _to_signed(world, procedure)
        enters, leaves = DAY + 35 * ONE, DAY + 49 * ONE
        assert effective < enters  # both after the procedure's effect date
        await _sync(world, procedure.id)
        sent = _state(await _row(world, EAN[0]))

        await _in_force(world, procedure, on=effective)
        on_effect = _state(await _row(world, EAN[0]))
        await _sync(world, procedure.id, on=enters)
        on_entry = _state(await _row(world, EAN[0]))
        await _sync(world, procedure.id, on=leaves)
        on_exit = _state(await _row(world, EAN[0]))

        ref = str(procedure.id)
        last = leaves - ONE
        assert sent == (LEAVING, None, last, ref)
        assert on_effect == (AUTHORIZED, enters, last, ref)
        assert on_entry == (LEAVING, enters, last, ref)
        assert (ACTIVE, enters.isoformat()) in await _written(world)
        assert on_exit == (ENDED, enters, last, ref)

    async def test_an_exit_after_the_effect_date_keeps_it_active_until_then(self, world):
        leaves = DAY + 60 * ONE
        procedure = await _filed(world, _entry(world, DAY))
        await _waits(world, DAY, leaves - ONE)
        await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, procedure)
        assert DAY < effective < leaves

        await _in_force(world, procedure, on=effective)
        in_force = _state(await _row(world, EAN[0]))
        await _sync(world, procedure.id, on=leaves)
        after = _state(await _row(world, EAN[0]))

        assert in_force == (LEAVING, effective, leaves - ONE, str(procedure.id))
        assert (ACTIVE, effective.isoformat()) in await _written(world)
        assert after == (ENDED, effective, leaves - ONE, str(procedure.id))

    async def test_both_before_the_effect_date_the_grd_adds_and_removes_it_at_once(self, world):
        procedure = await _filed(world, _entry(world, DAY))
        await _filed(world, _exit(world, DAY + 3 * ONE))
        effective = await _to_signed(world, procedure)
        await _sync(world, procedure.id)
        sent = _state(await _row(world, EAN[0]))

        await _in_force(world, procedure, on=effective)

        assert sent == (LEAVING, None, None, str(procedure.id))
        assert _state(await _row(world, EAN[0])) == (
            WITHDRAWN,
            None,
            None,
            str(procedure.id),
        )

    async def test_sent_before_the_effect_date_is_known_it_reads_leaving(self, world):
        procedure = await _filed(world, _entry(world, DAY + 35 * ONE))
        await _filed(world, _exit(world, DAY + 49 * ONE))

        await _send(world, procedure)
        await _sync(world, procedure.id)

        # Its effect date is not known yet, nor the days each takes effect.
        # Leaving, as any row whose exit is due: never pending beside the
        # meter's next procedure (the core's EXCLUDE).
        assert _state(await _row(world, EAN[0])) == (LEAVING, None, None, str(procedure.id))

    async def test_out_then_back_in_one_procedure_ends_where_the_meter_ends(self, world):
        """Three moves (in, out, in): two stays, each on its own row."""
        procedure = await _filed(world, _entry(world, DAY + 35 * ONE))
        await _filed(world, _exit(world, DAY + 49 * ONE))
        back = DAY + 70 * ONE
        await _filed(world, _entry(world, back))
        effective = await _to_signed(world, procedure)

        await _in_force(world, procedure, on=effective)
        await _sync(world, procedure.id, on=back)

        ref = str(procedure.id)
        assert _state(await _row(world, EAN[0])) == (ENDED, DAY + 35 * ONE, DAY + 48 * ONE, ref)
        assert _state(await _row(world, EAN[0], stay=2)) == (ACTIVE, back, None, ref)

    async def test_a_lone_entry_dated_after_the_effect_date_is_authorised_until_it(self, world):
        enters = DAY + 40 * ONE
        procedure = await _filed(world, _entry(world, enters))
        effective = await _to_signed(world, procedure)

        await _in_force(world, procedure, on=effective)
        before = _state(await _row(world, EAN[0]))
        tracked = await effects.tracked_dossiers(world.session, world.id_community)
        await _sync(world, procedure.id, on=enters)

        assert before == (AUTHORIZED, enters, None, str(procedure.id))
        assert procedure.id in tracked
        assert _state(await _row(world, EAN[0])) == (ACTIVE, enters, None, str(procedure.id))
        # Written on its day: the daily job no longer re-plans it.
        assert procedure.id not in await effects.tracked_dossiers(world.session, world.id_community)

    async def test_a_lone_exit_dated_after_the_effect_date_is_leaving_until_it(self, world):
        added = await _active(world)
        since = _state(await _row(world, EAN[0]))[1]
        leaves = LATER + 60 * ONE
        removal = await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, removal, day=LATER)
        assert effective < leaves

        await _in_force(world, removal, on=effective)
        before = _state(await _row(world, EAN[0]))
        await _sync(world, removal.id, on=leaves)

        assert before == (LEAVING, since, leaves - ONE, str(removal.id))
        assert _state(await _row(world, EAN[0])) == (ENDED, since, leaves - ONE, str(removal.id))
        assert added.id != removal.id


# -- 9. a move of what was already sent: the corrective draft -------------------------


class TestACorrectionOfWhatWasSent:
    """Decision B: crm-backend takes back what it announced and announces it
    again, the GRD already told. The take-back cannot undo what was sent: one
    corrective draft holds it and the step announced again."""

    async def test_a_sent_entry_moved_gives_its_exit_then_its_new_entry(self, world):
        enters, moved_to = DAY + 35 * ONE, DAY + 63 * ONE
        first = await _filed(world, _entry(world, enters))
        first_effect = await _to_signed(world, first)

        outcomes = await _told(
            world,
            *_moved(world, kind="entry", was=enters, now_on=moved_to, correction=str(uuid.uuid4())),
        )

        assert outcomes == [EventOutcome.ROUTED] * 2
        standing = await _standing(world)
        assert standing == [
            ("FAKE_CHANGE", ProcedureStatus.SENT, [("meter_added", enters.isoformat())]),
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_removed", enters.isoformat()),
                    ("meter_added", moved_to.isoformat()),
                ],
            ),
        ]
        corrective = (await procedures(world))[-1]
        assert corrective.variant == "full"  # an entry: the authorisation route
        rows = await _rows(world)
        # No first day: it never was active.
        assert _origin_row(rows, first.id)[:3] == (LEAVING, None, None)
        assert _origin_row(rows, corrective.id)[0] == TO_NOTIFY

        # The first goes in force, the correction is sent, then in force.
        await _in_force(world, first, on=first_effect)
        await _sync(world, first.id, corrective.id, on=enters)
        corrective_effect = await _to_signed(world, corrective, day=LATER)
        await _sync(world, first.id, corrective.id, on=enters)
        rows = await _rows(world)
        sent = (_origin_row(rows, first.id), _origin_row(rows, corrective.id))
        await _in_force(world, corrective, on=corrective_effect)
        rows = await _rows(world)

        starts = max(corrective_effect, moved_to)
        assert sent == (
            (LEAVING, enters, corrective_effect - ONE, str(corrective.id)),
            (AUTHORIZED, starts, None, str(corrective.id)),
        )
        assert _origin_row(rows, first.id) == (
            ENDED,
            enters,
            corrective_effect - ONE,
            str(corrective.id),
        )
        assert _origin_row(rows, corrective.id)[:2] == (
            ACTIVE if corrective_effect >= moved_to else AUTHORIZED,
            starts,
        )

    async def test_a_sent_exit_moved_gives_its_entry_back_then_its_new_exit(self, world):
        await _active(world)
        first = await _filed(world, _exit(world, DAY + 35 * ONE))
        first_effect = await _to_signed(world, first)
        moved_to = LATER + 60 * ONE

        outcomes = await _told(
            world,
            *_moved(
                world,
                kind="exit",
                was=DAY + 35 * ONE,
                now_on=moved_to,
                correction=str(uuid.uuid4()),
            ),
        )

        assert outcomes == [EventOutcome.ROUTED] * 2
        assert (await _standing(world))[1:] == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.SENT,
                [("meter_removed", (DAY + 35 * ONE).isoformat())],
            ),
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_added", (DAY + 35 * ONE).isoformat()),
                    ("meter_removed", moved_to.isoformat()),
                ],
            ),
        ]
        corrective = (await procedures(world))[-1]
        assert _state(await _row(world, EAN[0], origin=corrective.id))[0] == TO_NOTIFY

        await _in_force(world, first, on=first_effect)
        corrective_effect = await _to_signed(world, corrective, day=LATER)
        assert corrective_effect < moved_to < corrective_effect + 60 * ONE
        await _waits(world, DAY + 35 * ONE, moved_to - ONE)
        await _sync(world, corrective.id, on=first_effect)
        sent = _state(await _row(world, EAN[0], origin=corrective.id))
        await _in_force(world, corrective, on=corrective_effect)
        in_force = _state(await _row(world, EAN[0], origin=corrective.id))
        await _sync(world, corrective.id, on=moved_to)
        after = _state(await _row(world, EAN[0], origin=corrective.id))

        last = moved_to - ONE
        ref = str(corrective.id)
        assert sent == (LEAVING, None, last, ref)
        assert in_force == (LEAVING, corrective_effect, last, ref)
        assert (ACTIVE, corrective_effect.isoformat()) in await _written(world)
        assert after == (ENDED, corrective_effect, last, ref)
        # The row the first exit moved (the meter's active one) ended on its day.
        first_row = [r for r in await _rows(world) if r["regulatory_ref"] == str(first.id)]
        assert [r["regulatory_status"] for r in first_row] == [ENDED]

    async def test_on_the_authorisation_route_the_correction_is_a_modification(
        self, db_session, tmp_path
    ):
        from tests.engine.test_routing_phase4 import _created, _opening_plugin

        world = await make_world(db_session, plugin=_opening_plugin(tmp_path))
        opened = await route(world, _created(world, world.operation))
        enters, moved_to = DAY + 35 * ONE, DAY + 63 * ONE
        await route(world, _entry(world, enters))
        request = await dossier(world, opened.dossiers[0])
        ctx = await context_of_procedure(world.session, world.plugin, request)
        await move_to_step(world.session, ctx, request, "ready", day=DAY)
        await move_to_step(world.session, ctx, request, "sent", day=DAY)

        await _told(
            world,
            *_moved(world, kind="entry", was=enters, now_on=moved_to, correction=str(uuid.uuid4())),
        )

        standing = await _standing(world)
        assert standing == [
            (
                "FAKE_OPENING",
                ProcedureStatus.SENT,
                [("operation_created", None), ("meter_added", enters.isoformat())],
            ),
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_removed", enters.isoformat()),
                    ("meter_added", moved_to.isoformat()),
                ],
            ),
        ]

    async def test_a_redelivered_event_files_nothing_twice(self, world):
        enters = DAY + 35 * ONE
        first = await _filed(world, _entry(world, enters))
        await _send(world, first)
        take_back, again = _moved(
            world, kind="entry", was=enters, now_on=DAY + 63 * ONE, correction=str(uuid.uuid4())
        )
        await _told(world, take_back, again)
        before = [(c.id, c.status, c.id_dossier) for c in await changes(world)]

        for core_event in (take_back, again):
            with pytest.raises(DuplicateEventError):
                await route(world, core_event)

        assert [(c.id, c.status, c.id_dossier) for c in await changes(world)] == before


class TestACorrectionFollowedToTheEnd:
    """Decision B's two corrective shapes under option A, each followed to its
    last badge: the first procedure in force, the correction sent, signed, in
    force, then the days of its moves come. The order of the moves decides
    where the meter ends (exit then entry: in; entry then exit: out), whatever
    the order of their dates."""

    @staticmethod
    async def _correct(world: World, kind: str, was: datetime.date, now_on: datetime.date):
        await _told(
            world, *_moved(world, kind=kind, was=was, now_on=now_on, correction=str(uuid.uuid4()))
        )
        corrective = (await procedures(world))[-1]
        effect = await _to_signed(world, corrective, day=LATER)
        return corrective, effect

    @staticmethod
    async def _states(world: World) -> dict[int, tuple]:
        return {r["id_dossier_origin"]: _state(r)[:3] for r in await _rows(world)}

    @pytest.mark.parametrize(("was", "now_on"), [(7, 40), (40, 7)], ids=["later", "earlier"])
    async def test_a_sent_entry_moved_before_the_effect_date_stays_active(self, world, was, now_on):
        was_on, moved_to = DAY + was * ONE, DAY + now_on * ONE
        first = await _filed(world, _entry(world, was_on))
        first_effect = await _to_signed(world, first)
        await _in_force(world, first, on=first_effect)
        starts = max(first_effect, was_on)
        corrective, effect = await self._correct(world, "entry", was_on, moved_to)
        assert max(was_on, moved_to) < effect  # both before the correction's effect date

        await _in_force(world, corrective, on=effect)
        await _sync(world, first.id, corrective.id, on=effect + 30 * ONE)

        assert await self._states(world) == {
            first.id: (ENDED, starts, effect - ONE),
            corrective.id: (ACTIVE, effect, None),
        }

    async def test_a_sent_entry_moved_after_the_effect_date_is_active_from_its_day(self, world):
        was_on = DAY + 7 * ONE
        first = await _filed(world, _entry(world, was_on))
        first_effect = await _to_signed(world, first)
        await _in_force(world, first, on=first_effect)
        moved_to = LATER + 60 * ONE
        corrective, effect = await self._correct(world, "entry", was_on, moved_to)
        assert effect < moved_to

        await _in_force(world, corrective, on=effect)
        at_effect = await self._states(world)
        await _sync(world, corrective.id, on=moved_to)

        assert at_effect == {
            first.id: (ENDED, first_effect, effect - ONE),
            corrective.id: (AUTHORIZED, moved_to, None),
        }
        assert (await self._states(world))[corrective.id] == (ACTIVE, moved_to, None)

    @pytest.mark.parametrize(
        ("now_on", "ends"),
        [(160, "new"), (125, "new"), (60, "effect")],
        ids=["later", "earlier-after-effect", "earlier-before-effect"],
    )
    async def test_a_sent_exit_moved_is_active_until_its_new_day(self, world, now_on, ends):
        """The first exit's own day comes after the correction takes effect:
        the correction rules from its day on, so the meter stays until the day
        before max(effect date, new day), then ends."""
        active = await _active(world)
        since = _state(await _row(world, EAN[0]))[1]
        was_on = DAY + 130 * ONE
        first = await _filed(world, _exit(world, was_on))
        first_effect = await _to_signed(world, first)
        await _in_force(world, first, on=first_effect)
        moved_to = DAY + now_on * ONE
        corrective, effect = await self._correct(world, "exit", was_on, moved_to)
        assert effect < was_on
        last = max(effect, moved_to) - ONE
        assert last == (moved_to - ONE if ends == "new" else effect - ONE)

        await _in_force(world, corrective, on=effect)
        await _sync(world, first.id, corrective.id, on=max(was_on, moved_to) + ONE)

        states = await self._states(world)
        if moved_to > was_on:  # two rows, one after the other
            assert states[active.id] == (ENDED, since, was_on - ONE)
            assert states[corrective.id] == (ENDED, was_on, last)
        else:
            assert states[active.id] == (ENDED, since, last)
            assert states[corrective.id][0] == WITHDRAWN

    async def test_a_sent_exit_in_force_before_the_correction_leaves_a_gap(self, world):
        """The first exit took effect before the correction did (option A: the
        GRD applies nothing before an amendment takes effect): the meter was
        out from it, and is back from the correction's effect date."""
        active = await _active(world)
        since = _state(await _row(world, EAN[0]))[1]
        was_on = DAY + 35 * ONE
        first = await _filed(world, _exit(world, was_on))
        first_effect = await _to_signed(world, first)
        await _in_force(world, first, on=was_on)
        moved_to = LATER + 60 * ONE
        corrective, effect = await self._correct(world, "exit", was_on, moved_to)

        await _in_force(world, corrective, on=effect)
        await _sync(world, first.id, corrective.id, on=moved_to)

        assert await self._states(world) == {
            active.id: (ENDED, since, max(first_effect, was_on) - ONE),
            corrective.id: (ENDED, effect, moved_to - ONE),
        }


class TestALateEffectWrittenByTheDailyJob:
    """Option A's first limit: a change whose own day comes after its
    procedure went in force is written on that day by the daily job."""

    async def test_a_skipped_day_is_caught_up_and_then_left_alone(self, world):
        enters = DAY + 40 * ONE
        procedure = await _filed(world, _entry(world, enters))
        effective = await _to_signed(world, procedure)
        await _in_force(world, procedure, on=effective)
        assert procedure.id in await effects.tracked_dossiers(world.session, world.id_community)

        # The job did not run on ``enters``; it runs three days later.
        caught_up = datetime.datetime.combine(enters + 3 * ONE, datetime.time(6), tzinfo=UTC)
        synced = await effects.sync(
            world.session,
            world.session,
            SqlEngineCrmRead(world.session),
            SqlCoreEffects(world.session),
            world.registry,
            world.id_community,
            [procedure.id],
            now=caught_up,
        )

        assert synced
        assert _state(await _row(world, EAN[0])) == (ACTIVE, enters, None, str(procedure.id))
        assert procedure.id not in await effects.tracked_dossiers(world.session, world.id_community)
        assert await _plan(world, procedure.id, on=enters + 4 * ONE) == []


# -- 6. a deferred change moved in the CRM keeps its deferral -------------------------


class TestADeferredChangeMoved:
    """Decision A: deferred, then moved in the CRM, it stays deferred, with its
    original deferral; audited ``deferral_carried``. With no correction_id on
    the events (an older crm-backend), it comes back attached, audited
    ``deferral_lost``."""

    async def test_an_entry_stays_deferred_on_its_new_date(self, world):
        enters, moved_to = DAY + 35 * ONE, DAY + 63 * ONE
        draft = await _filed(world, _entry(world, enters))
        deferred = await _defer(world, draft)
        correction = str(uuid.uuid4())
        notes = []  # what filing reported

        outcomes = await _told(
            world,
            *_moved(world, kind="entry", was=enters, now_on=moved_to, correction=correction),
            notes=notes,
        )

        assert outcomes == [EventOutcome.ROUTED] * 2
        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [("meter_added", moved_to.isoformat(), "deferred")],
            )
        ]
        back = next(c for c in await changes(world) if c.status == int(ChangeStatus.DEFERRED))
        assert back.payload_json["deferred"] == deferred.payload_json["deferred"]
        assert back.payload_json["deferral_carried"] == {
            "from": deferred.id,
            "correction_id": correction,
        }
        (note,) = notes
        assert (note.action, note.id_dossier) == ("deferral_carried", back.id_dossier)
        assert note.payload["change"] == back.id and note.payload["taken_back"] == deferred.id
        assert [_state(r)[0] for r in await _rows(world)][-1] == TO_NOTIFY

    async def test_an_exit_stays_deferred_on_its_new_date(self, world):
        await _active(world)
        leaves, moved_to = DAY + 35 * ONE, DAY + 63 * ONE
        draft = await _filed(world, _exit(world, leaves))
        await _defer(world, draft)

        await _told(
            world,
            *_moved(world, kind="exit", was=leaves, now_on=moved_to, correction=str(uuid.uuid4())),
        )

        assert (await _standing(world))[1:] == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [("meter_removed", moved_to.isoformat(), "deferred")],
            )
        ]
        assert _state(await _row(world, EAN[0]))[0] == LEAVING

    async def test_without_a_correction_id_it_comes_back_attached_and_says_so(self, world):
        enters, moved_to = DAY + 35 * ONE, DAY + 63 * ONE
        draft = await _filed(world, _entry(world, enters))
        deferred = await _defer(world, draft)
        notes = []  # what filing reported

        await _told(
            world,
            *_moved(world, kind="entry", was=enters, now_on=moved_to, correction=None),
            notes=notes,
        )

        assert await _standing(world) == [
            ("FAKE_CHANGE", ProcedureStatus.DRAFT, [("meter_added", moved_to.isoformat())])
        ]
        (note,) = notes
        assert note.action == "deferral_lost"
        assert note.payload["taken_back"] == deferred.id

    @pytest.mark.parametrize("taken_back_with", [None, "correction"])
    async def test_a_meter_added_again_by_hand_later_inherits_nothing(self, world, taken_back_with):
        """The record deleted (the step taken back, nothing announced again),
        then the meter added by hand weeks later: a change of its own."""
        enters = DAY + 35 * ONE
        draft = await _filed(world, _entry(world, enters))
        await _defer(world, draft)
        correction = str(uuid.uuid4()) if taken_back_with else None
        await _told(world, _exit(world, enters, reason=TAKEN_BACK, correction=correction))
        notes = []  # what filing reported

        await _told(
            world,
            _entry(world, enters + 21 * ONE, at=NOW + datetime.timedelta(days=21)),
            notes=notes,
        )

        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [("meter_added", (enters + 21 * ONE).isoformat())],
            )
        ]
        assert notes == []

    async def test_a_correction_of_several_steps_keeps_each_deferral(self, world):
        """In on D1 then out on D2, both deferred; the entry moved to D1': the
        core takes back the exit then the entry (latest first), then announces
        the entry and the exit again, all under one correction_id."""
        d1, d2, d1_moved = DAY + 35 * ONE, DAY + 63 * ONE, DAY + 42 * ONE
        draft = await _filed(world, _entry(world, d1))
        await _filed(world, _exit(world, d2))
        await _defer(world, draft, kind="meter_added")
        await _defer(world, draft, kind="meter_removed")
        correction = str(uuid.uuid4())

        await _told(
            world,
            _entry(world, d2, reason=TAKEN_BACK, correction=correction),
            _exit(world, d1, reason=TAKEN_BACK, correction=correction),
            _entry(world, d1_moved, correction=correction),
            _exit(world, d2, correction=correction),
        )

        assert await _standing(world) == [
            (
                "FAKE_CHANGE",
                ProcedureStatus.DRAFT,
                [
                    ("meter_added", d1_moved.isoformat(), "deferred"),
                    ("meter_removed", d2.isoformat(), "deferred"),
                ],
            )
        ]


# -- 4. a comeback waits with the exit it answers -------------------------------------


class TestAMoveWaitsWithTheMoveItAnswers:
    async def test_an_exit_after_a_deferred_entry_is_deferred_with_it(self, world):
        enters = DAY + 35 * ONE
        draft = await _filed(world, _entry(world, enters))
        deferred = await _defer(world, draft)

        await _told(world, _exit(world, enters + 28 * ONE))

        (exit_,) = [c for c in await changes(world) if c.kind == "meter_removed"]
        assert exit_.status == ChangeStatus.DEFERRED
        assert exit_.payload_json["deferred"]["waits_with"] == deferred.id
        assert exit_.id_dossier == draft.id

    async def test_a_move_after_an_attached_one_is_filed_as_usual(self, world):
        enters = DAY + 35 * ONE
        draft = await _filed(world, _entry(world, enters))

        await _told(world, _exit(world, enters + 28 * ONE))

        assert [c.status for c in await changes(world, draft.id)] == [ChangeStatus.ATTACHED] * 2


# -- 1. an inverse held by another procedure -----------------------------------------


class TestAnInverseInAnotherProcedure:
    """Removal in a modification draft, then the operation's authorisation
    request opens (it absorbs meter changes), then the meter comes back: the
    comeback goes where its exit is, never into the request."""

    @staticmethod
    async def _removed_then_request(db_session, tmp_path):
        from tests.engine.test_routing_phase4 import _created, _opening_plugin

        world = await make_world(db_session, plugin=_opening_plugin(tmp_path))
        await _active(world)
        removal = await _filed(world, _exit(world, DAY + 35 * ONE))
        assert removal.family == "FAKE_CHANGE"
        opened = await route(world, _created(world, world.operation))
        request = await dossier(world, opened.dossiers[0])
        assert (request.family, request.status) == ("FAKE_OPENING", ProcedureStatus.DRAFT)
        return world, removal, request

    async def test_taken_back_the_same_day_it_undoes_the_exit(self, db_session, tmp_path):
        world, removal, request = await self._removed_then_request(db_session, tmp_path)

        await _told(world, _entry(world, DAY + 35 * ONE, reason=TAKEN_BACK))

        assert [c.kind for c in await changes(world, request.id)] == ["operation_created"]
        assert {c.status for c in await changes(world, removal.id)} == {ChangeStatus.CANCELLED}
        assert (await dossier(world, removal.id)).status == ProcedureStatus.CANCELLED
        assert _state(await _row(world, EAN[0]))[0] == ACTIVE

    async def test_back_on_another_day_it_is_notified_with_the_exit(self, db_session, tmp_path):
        world, removal, request = await self._removed_then_request(db_session, tmp_path)

        await _told(world, _entry(world, DAY + 70 * ONE))

        assert [c.kind for c in await changes(world, request.id)] == ["operation_created"]
        assert [(c.kind, c.status) for c in await changes(world, removal.id)] == [
            ("meter_removed", ChangeStatus.ATTACHED),
            ("meter_added", ChangeStatus.ATTACHED),
        ]

    async def test_a_meter_with_nothing_pending_still_goes_into_the_request(
        self, db_session, tmp_path
    ):
        world, _removal, request = await self._removed_then_request(db_session, tmp_path)

        await _told(world, _entry(world, DAY, ean=EAN[1]))

        assert sorted(c.kind for c in await changes(world, request.id)) == [
            "meter_added",
            "operation_created",
        ]


# -- 8 and 5. the baseline and a removal sent, or in force, before it -----------------


class TestTheBaselineAfterARemoval:
    @staticmethod
    async def _on_the_photo(db_session) -> World:
        world = await make_world(db_session)
        await add_meter(world, EAN[0])
        return world

    @pytest.mark.parametrize("answer", [Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_an_entry_answered_after_its_removal_was_sent_is_the_one_it_ends(
        self, db_session, answer
    ):
        """The removal was sent before the core had a row for the meter. The
        answer files the entry of the photo, older than it, on the baseline's
        row: that is the row the removal ends."""
        world = await self._on_the_photo(db_session)
        removal = await _filed(world, _exit(world, DAY + 35 * ONE))
        await _send(world, removal)
        await _sync(world, removal.id)
        assert await _rows(world) == []

        await (await _baseline_service(world)).confirm_baseline(
            world.id_community,
            [
                ChoiceIn(
                    item_key(1, world.operation, EAN[0]),
                    answer,
                    sent_date=DAY if answer == Choice.IN_PROGRESS else None,
                )
            ],
            actor="user-1",
        )
        (entry,) = [c for c in await changes(world) if c.kind == "meter_added"]
        await _sync(world, removal.id, entry.id_dossier)

        row = await _row(world, EAN[0])
        assert row["regulatory_status"] == (TO_NOTIFY if answer == Choice.NOT_NOTIFIED else LEAVING)
        (removed,) = [c for c in await changes(world) if c.id_dossier == removal.id]
        assert removed.payload_json["episode"]["origin"] == row["id_dossier_origin"]

    @pytest.mark.parametrize("days", [1, 90])
    async def test_that_entry_in_force_still_leaves_and_may_come_back(self, db_session, days):
        """In force, the answer's entry is still older than the removal sent:
        the meter leaves, and the next entry is its comeback."""
        world = await self._on_the_photo(db_session)
        removal = await _filed(world, _exit(world, DAY + 35 * ONE))
        await _send(world, removal)
        await (await _baseline_service(world)).confirm_baseline(
            world.id_community,
            [ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.NOT_NOTIFIED)],
            actor="user-1",
        )
        (entry,) = [c for c in await changes(world) if c.kind == "meter_added"]
        procedure = await dossier(world, entry.id_dossier or 0)
        effective = await _to_signed(world, procedure, day=LATER)
        await _in_force(world, procedure, on=effective)

        await _sync(world, removal.id, procedure.id, on=effective)
        again = await route(world, _entry(world, effective + days * ONE, at=NOW + 120 * ONE))

        row = await _row(world, EAN[0])
        assert (row["regulatory_status"], row["regulatory_ref"]) == (LEAVING, str(removal.id))
        assert again.outcome == EventOutcome.ROUTED

    async def test_a_removal_in_force_ahead_of_its_day_leaves_the_row_leaving(self, db_session):
        """Its own day still to come at the confirmation: leaving until then,
        and ended once the day has come (the daily job re-plans the removal)."""
        world = await self._on_the_photo(db_session)
        leaves = DAY + 60 * ONE
        removal = await _filed(world, _exit(world, leaves))
        effective = await _to_signed(world, removal)
        await _in_force(world, removal, on=effective)
        since = datetime.date(2025, 6, 1)

        await (await _baseline_service(world)).confirm_baseline(
            world.id_community,
            [ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.ACTIVE, effective_date=since)],
            actor="user-1",
        )
        (row,) = await _rows(world)
        confirmed = (row["regulatory_status"], row["valid_from"], row["valid_to"])
        assert removal.id in await effects.tracked_dossiers(world.session, world.id_community)
        await _sync(world, removal.id, on=leaves)

        assert confirmed == (LEAVING, since, leaves - ONE)
        (row,) = await _rows(world)
        assert (row["regulatory_status"], row["valid_from"], row["valid_to"]) == (
            ENDED,
            since,
            leaves - ONE,
        )

    async def test_confirming_active_a_meter_that_left_since_writes_it_ended(self, db_session):
        """Point 5: the removal went in force while the baseline waited."""
        world = await self._on_the_photo(db_session)
        removal = await _filed(world, _exit(world, DAY))
        effective = await _to_signed(world, removal)
        await _in_force(world, removal, on=effective)
        since = datetime.date(2025, 6, 1)

        await (await _baseline_service(world)).confirm_baseline(
            world.id_community,
            [ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.ACTIVE, effective_date=since)],
            actor="user-1",
        )

        (row,) = await _rows(world)
        assert (row["regulatory_status"], row["valid_from"], row["valid_to"]) == (
            ENDED,
            since,
            effective - ONE,
        )

    async def test_confirming_active_does_not_collide_with_its_comeback_in_force(self, db_session):
        world = await self._on_the_photo(db_session)
        removal = await _filed(world, _exit(world, DAY))
        await _send(world, removal)
        back = await _filed(world, _entry(world, DAY + 70 * ONE, at=NOW + 30 * ONE))
        assert back.id != removal.id
        removal = await dossier(world, removal.id)
        await _answer(world, removal, "approval")
        await _answer(world, removal, "signed_return")
        await _in_force(world, removal, on=removal.effective_date)
        back_effect = await _to_signed(world, back, day=LATER)
        await _in_force(world, back, on=back_effect)
        assert _state(await _row(world, EAN[0], origin=back.id))[0] == ACTIVE

        await (await _baseline_service(world)).confirm_baseline(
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

        rows = await _rows(world)
        assert [r["regulatory_status"] for r in rows if r["id_dossier_origin"] != back.id] == [
            ENDED
        ]
        assert _state(await _row(world, EAN[0], origin=back.id))[0] == ACTIVE

    async def test_a_comeback_after_a_removal_in_force_is_filed_before_the_confirmation(
        self, db_session
    ):
        world = await self._on_the_photo(db_session)
        removal = await _filed(world, _exit(world, DAY))
        effective = await _to_signed(world, removal)
        await _in_force(world, removal, on=effective)

        back = await route(world, _entry(world, DAY + 70 * ONE, at=NOW + 30 * ONE))

        assert back.outcome == EventOutcome.ROUTED


# -- 3. rows stranded on a closed procedure no longer steer the routing ------------------


class TestAStrandedDeferral:
    """The old code cancelled drafts a deferred change still waited on. Such a
    change carries nothing: it no longer makes the routing skip an event."""

    @staticmethod
    async def _stranded(world: World, core_event: CoreEvent) -> DossierModel:
        draft = await _filed(world, core_event)
        await _defer(world, draft)
        await _step(world, draft, "cancelled")  # what the old code did, deferral left behind
        assert [c.status for c in await changes(world, draft.id)] == [ChangeStatus.DEFERRED]
        return draft

    async def test_an_addition_is_filed_again(self, world):
        await self._stranded(world, _entry(world, DAY + 35 * ONE))

        again = await route(world, _entry(world, DAY + 35 * ONE, at=NOW + 30 * ONE))

        assert again.outcome == EventOutcome.ROUTED

    async def test_a_removal_is_filed_again(self, world):
        await _active(world)
        await self._stranded(world, _exit(world, DAY + 35 * ONE))

        again = await route(world, _exit(world, DAY + 35 * ONE, at=NOW + 30 * ONE))

        assert again.outcome == EventOutcome.ROUTED
