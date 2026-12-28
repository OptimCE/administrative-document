"""The core is told of a correction once, on its last event in the operation
(crm-backend's ``correction_last``), or in the last of its operations, and a
draft emptied midway is not cancelled under the steps that come back to it."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from engine.events import CoreEvent
from engine.routing import RoutingResult
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.test_corrected_steps import MOVED, _drafts
from tests.engine.test_corrections import _corrected, _in_operation, _job
from tests.engine.test_effects import _to_signed
from tests.engine.test_moves import (
    DAY,
    ONE,
    TAKEN_BACK,
    _active,
    _defer,
    _entry,
    _exit,
    _filed,
    _flagged,
    _in_force,
    _send,
    _sync,
    _told,
)
from tests.engine.world import (
    EAN,
    World,
    add_meter,
    changes,
    dossier,
    make_world,
    procedures,
    route,
)

D1, D2, D3, D4 = (DAY + days * ONE for days in (60, 90, 120, 150))


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


async def _events(world: World, *events, sync: bool = True) -> list[RoutingResult]:
    results = []
    for core_event in events:
        result = await route(world, core_event)
        results.append(result)
        if sync and result.to_sync:
            await _sync(world, *result.to_sync)
    return results


async def _core(world: World) -> list[tuple]:
    rows = await world.session.execute(
        text(
            "SELECT id_dossier_origin, regulatory_status, valid_from, valid_to "
            "FROM regulatory_link_status WHERE subject_ref = :e ORDER BY id"
        ),
        {"e": EAN[0]},
    )
    return [tuple(row) for row in rows]


async def _records(world: World) -> list[int]:
    return list(
        await world.session.scalars(
            text("SELECT status FROM meter_data WHERE ean = :e ORDER BY start_date"), {"e": EAN[0]}
        )
    )


def _entry_moved(world: World) -> list[CoreEvent]:
    """In on D1, out on D2, in again on D3; the entry moved to D1 + 5."""
    return _corrected(
        world,
        "c",
        ("out", D3, TAKEN_BACK),
        ("in", D2, TAKEN_BACK),
        ("out", D1, TAKEN_BACK),
        ("in", D1 + 5 * ONE, MOVED),
        ("out", D2, MOVED),
        ("in", D3, MOVED),
    )


class TestTheCoreIsToldOnTheLastEvent:
    async def test_every_procedure_it_touched_and_only_then(self, world):
        sent = await _filed(world, _entry(world, D1))
        await _send(world, sent)
        await _sync(world, sent.id)
        draft = await _filed(world, _exit(world, D2), _entry(world, D3))
        before = await _core(world)

        results = await _events(world, *_flagged(_entry_moved(world)))

        assert [r.to_sync for r in results[:-1]] == [()] * 5
        assert set(results[-1].to_sync) == {draft.id}
        assert await _core(world) != before
        assert (await _drafts(world))[-1] == [
            ("meter_removed", D1.isoformat()),
            ("meter_added", (D1 + 5 * ONE).isoformat()),
            ("meter_removed", D2.isoformat()),
            ("meter_added", D3.isoformat()),
        ]

    async def test_nothing_is_written_midway(self, world):
        sent = await _filed(world, _entry(world, D1))
        await _send(world, sent)
        await _filed(world, _exit(world, D2), _entry(world, D3))
        await _sync(world, sent.id)
        before = await _core(world)

        for core_event in _flagged(_entry_moved(world))[:-1]:
            await _events(world, core_event)

            assert await _core(world) == before

    async def test_without_the_flag_after_each_event(self, world):
        """A crm-backend that does not know it: as before."""
        sent = await _filed(world, _entry(world, D1))
        await _send(world, sent)
        await _filed(world, _exit(world, D2), _entry(world, D3))

        results = await _events(world, *_entry_moved(world))

        assert [r.to_sync for r in results] == [r.dossiers for r in results]
        assert all(r.dossiers for r in results)

    async def test_an_ordinary_event_is_told_at_once(self, world):
        (result,) = await _events(world, *_flagged([_entry(world, D1)]))

        assert result.to_sync == result.dossiers != ()

    async def test_a_last_event_that_files_nothing_tells_the_rest(self, world):
        """The second stay was excluded: announced again, it stays out, and
        the first one's move is told all the same."""
        first = await _filed(world, _entry(world, D1), _exit(world, D2))
        await _filed(world, _entry(world, D3))
        (comeback,) = [
            c
            for c in await changes(world, first.id)
            if c.payload_json["effective_date"] == D3.isoformat()
        ]
        comeback.status = int(ChangeStatus.EXCLUDED)
        await world.session.flush()

        results = await _events(world, *_flagged(_entry_moved(world)))

        assert results[-1].outcome == EventOutcome.ALREADY_REFLECTED
        assert results[-1].dossiers == ()
        assert results[-1].to_sync == (first.id,)

    async def test_a_deferred_comeback_is_never_active_before_the_grd_has_it(self, world):
        """Midway the exit is no more in the draft: told then, the meter would
        be in without an end, and the CRM would make its later record active."""
        entry = await _filed(world, _entry(world, DAY))
        effect = await _to_signed(world, entry)
        await add_meter(world, EAN[0], start=effect, end=D1 - ONE, status=3)
        await add_meter(world, EAN[0], start=D2, status=3)
        draft = await _filed(world, _exit(world, D1), _entry(world, D2))
        await _defer(world, draft, kind="meter_added")
        await _in_force(world, entry, on=effect)
        assert await _records(world) == [1, 3]

        moved = _corrected(
            world,
            "c",
            ("out", D2, TAKEN_BACK),
            ("in", D1, TAKEN_BACK),
            ("out", D1 + 5 * ONE, MOVED),
            ("in", D2, MOVED),
        )
        for core_event in _flagged(moved):
            await _events(world, core_event)
            assert await _records(world) == [1, 3]


class TestADraftEmptiedMidway:
    async def test_the_steps_announced_again_come_back_to_it(self, world):
        draft = await _filed(world, _entry(world, D1))

        await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))

        assert [p.id for p in await procedures(world)] == [draft.id]
        assert await _drafts(world) == [[("meter_added", D2.isoformat())]]

    async def test_left_empty_it_is_cancelled_on_the_last(self, world):
        draft = await _filed(world, _entry(world, D1), _exit(world, D2))

        results = await _events(
            world,
            *_flagged(_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D1, TAKEN_BACK))),
        )

        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED
        assert results[-1].to_sync == (draft.id,)
        assert [row[1] for row in await _core(world)] == [RegulatoryStatus.WITHDRAWN]

    async def test_emptied_midway_by_a_last_event_that_files_nothing(self, world):
        """Its exit was never told (the entry excluded): the last take-back is
        of a step the GRD never heard of, and the draft is empty since."""
        draft = await _filed(world, _entry(world, D1), _exit(world, D2))
        entry, exit_ = await changes(world, draft.id)
        entry.status = int(ChangeStatus.EXCLUDED)
        await world.session.flush()

        results = await _events(
            world,
            *_flagged(_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D1, TAKEN_BACK))),
        )

        assert (results[-1].outcome, results[-1].dossiers) == (EventOutcome.ALREADY_REFLECTED, ())
        assert exit_.status == ChangeStatus.CANCELLED
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED


class TestTheLastEventNeverComes:
    """Parked on the DLQ: until the daily job, the badges stay as they were
    before the correction; then they say what was filed."""

    async def _cut_short(self, world: World) -> DossierModel:
        draft = await _filed(world, _entry(world, D1))
        await _events(
            world,
            *_flagged(_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))[:-1],
        )
        return draft

    async def test_the_daily_job_writes_what_was_filed(self, world):
        draft = await self._cut_short(world)
        assert [row[1] for row in await _core(world)] == [RegulatoryStatus.TO_NOTIFY]
        assert (await dossier(world, draft.id)).status == ProcedureStatus.DRAFT

        await _job(world, DAY + ONE)

        assert [row[1] for row in await _core(world)] == [RegulatoryStatus.WITHDRAWN]
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    async def test_replayed_after_it_the_step_is_filed(self, world):
        await self._cut_short(world)
        await _job(world, DAY + ONE)

        await _events(
            world,
            *_flagged(_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))[1:],
        )

        assert await _drafts(world) == [[("meter_added", D2.isoformat())]]

    async def test_a_calendar_procedure_is_not_emptied(self, world):
        """It never held a change."""
        await _job(world, DAY + ONE)
        held = [(p.id, p.status) for p in await procedures(world)]

        await _job(world, DAY + 2 * ONE)

        assert [(p.id, p.status) for p in await procedures(world)] == held


async def test_two_operations_once_both_are_corrected(world):
    """The first one's last event comes while the other is midway."""
    other = await create_sharing_operation(
        world.session, id_community=world.id_community, name="Op Nord"
    )
    await _active(world)
    out = await _filed(world, _exit(world, D1))
    into = await _filed(world, _in_operation(_entry(world, D1), other))
    for procedure in (out, into):
        await _send(world, procedure)

    results = await _events(
        world,
        *_flagged(
            [
                _in_operation(_exit(world, D1, reason=TAKEN_BACK, correction="c"), other),
                _entry(world, D1, reason=TAKEN_BACK, correction="c"),
                _exit(world, D2, correction="c"),
                _in_operation(_entry(world, D2, correction="c"), other),
            ]
        ),
    )

    assert [bool(r.to_sync) for r in results] == [False, False, False, True]
    drafts = {
        p.id_sharing_operation: p.id
        for p in await procedures(world)
        if p.status == int(ProcedureStatus.DRAFT)
    }
    assert set(drafts) == {world.operation, other}
    assert set(drafts.values()) <= set(results[3].to_sync)
