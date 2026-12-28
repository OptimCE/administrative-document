"""engine.repair and ``python -m worker.repair_stranded``: the rows the engine
left before the draft-removal fix (both kinds ``engine.repair`` lists), repaired
through the engine's own paths. The old code's leftovers are built by hand,
as it left them."""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from engine import repair
from engine.filing import context_of_procedure
from engine.lifecycle import move_to_step
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.conftest import create_sharing_operation
from tests.engine.test_end_of_operation import _ended, _running_operation
from tests.engine.test_moves import (
    DAY,
    ONE,
    _active,
    _defer,
    _entry,
    _exit,
    _filed,
    _rows,
    _standing,
    _step,
    _sync,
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
)
from worker import repair_stranded
from worker.engine_jobs import _JOBS_ADVISORY_LOCK_KEY
from worker.repair_stranded import _main, run

ENTERS = DAY + 35 * ONE


async def _stranded(world: World, procedure: DossierModel, *, reason: str = "compensated") -> None:
    """What the old code did: the draft cancelled, its deferral left on it."""
    ctx = await context_of_procedure(world.session, world.plugin, procedure)
    await move_to_step(
        world.session, ctx, procedure, "cancelled", day=DAY, context={"reason": reason}
    )


async def _diagnose(world: World) -> list[repair.Finding]:
    return await repair.diagnose(
        world.session, SqlEngineCrmRead(world.session), world.id_community, today=DAY
    )


async def _run(world: World, *, apply: bool):
    await world.session.commit()  # what the old code left is in the database
    (result,) = await run(
        world.session,
        world.session,
        world.registry,
        communities=[world.id_community],
        apply=apply,
        now=NOW,
        region_of=lambda _code: 1,
    )
    return result


async def _deferred_entry(world: World) -> tuple[DossierModel, ChangeModel]:
    draft = await _filed(world, _entry(world, ENTERS))
    change = await _defer(world, draft)
    await _stranded(world, draft)
    return draft, change


class TestAStrandedDeferral:
    async def test_a_dry_run_lists_it_and_writes_nothing(self, db_session):
        world = await make_world(db_session)
        draft, change = await _deferred_entry(world)
        await add_meter(world, EAN[0], start=ENTERS)  # the CRM still has it
        draft_id, change_id = draft.id, change.id

        result = await _run(world, apply=False)

        assert [(f.query, f.change, f.action) for f in result.findings] == [
            ("stranded", change_id, repair.REFILE)
        ]
        assert not result.applied
        held = await db_session.get(ChangeModel, change_id)
        assert held is not None
        await db_session.refresh(held)
        assert (held.status, held.id_dossier) == (ChangeStatus.DEFERRED, draft_id)

    async def test_an_addition_the_crm_still_has_is_refiled(self, db_session):
        world = await make_world(db_session)
        draft, change = await _deferred_entry(world)
        await add_meter(world, EAN[0], start=ENTERS)

        result = await _run(world, apply=True)

        await db_session.refresh(change)
        assert change.status == ChangeStatus.ATTACHED
        assert change.id_dossier != draft.id
        assert await _standing(world) == [
            ("FAKE_CHANGE", ProcedureStatus.DRAFT, [("meter_added", ENTERS.isoformat())])
        ]
        assert [r["regulatory_status"] for r in await _rows(world)][-1] == int(
            RegulatoryStatus.TO_NOTIFY
        )
        assert result.synced
        # Idempotent: nothing left to do.
        assert await _diagnose(world) == []

    async def test_an_addition_taken_back_since_is_excluded(self, db_session):
        world = await make_world(db_session)
        draft, change = await _deferred_entry(world)  # no meter in the CRM

        await _run(world, apply=True)

        await db_session.refresh(change)
        assert change.status == ChangeStatus.EXCLUDED
        assert change.payload_json["excluded"]["reason"] == "stranded_deferred"
        rows = await _rows(world)
        assert [(r["id_dossier_origin"], r["regulatory_status"]) for r in rows] == [
            (draft.id, int(RegulatoryStatus.WITHDRAWN))
        ]
        assert await _diagnose(world) == []

    async def test_a_removal_the_crm_confirms_is_refiled(self, db_session):
        world = await make_world(db_session)
        await _active(world)
        draft = await _filed(world, _exit(world, ENTERS))
        change = await _defer(world, draft)
        await _stranded(world, draft)

        await _run(world, apply=True)

        await db_session.refresh(change)
        assert change.status == ChangeStatus.ATTACHED
        assert (await _standing(world))[1:] == [
            ("FAKE_CHANGE", ProcedureStatus.DRAFT, [("meter_removed", ENTERS.isoformat())])
        ]
        (row,) = await _rows(world)
        assert row["regulatory_status"] == int(RegulatoryStatus.LEAVING)

    async def test_a_removal_of_a_meter_back_since_is_excluded(self, db_session):
        world = await make_world(db_session)
        await _active(world)
        draft = await _filed(world, _exit(world, ENTERS))
        change = await _defer(world, draft)
        await _stranded(world, draft)
        await add_meter(world, EAN[0], start=DAY)  # still in the operation

        await _run(world, apply=True)

        await db_session.refresh(change)
        assert change.status == ChangeStatus.EXCLUDED
        (row,) = await _rows(world)
        assert row["regulatory_status"] == int(RegulatoryStatus.ACTIVE)

    async def test_an_addition_moved_in_the_crm_since_is_refiled_on_its_new_day(self, db_session):
        world = await make_world(db_session)
        draft, change = await _deferred_entry(world)
        moved_to = ENTERS + 28 * ONE
        await add_meter(world, EAN[0], start=moved_to)

        result = await _run(world, apply=True)

        await db_session.refresh(change)
        assert (change.status, change.payload_json["effective_date"]) == (
            ChangeStatus.ATTACHED,
            moved_to.isoformat(),
        )
        assert [(f.action, f.moved_to) for f in result.findings] == [(repair.REFILE, moved_to)]
        assert change.id_dossier != draft.id

    async def test_one_followed_by_a_later_change_is_left_to_a_person(self, db_session):
        world = await make_world(db_session)
        _draft, change = await _deferred_entry(world)
        await _filed(world, _exit(world, ENTERS + 7 * ONE, at=NOW + 30 * ONE))

        result = await _run(world, apply=True)

        assert [(f.change, f.action) for f in result.findings] == [(change.id, repair.PERSON)]
        await db_session.refresh(change)
        assert change.status == ChangeStatus.DEFERRED


class TestStrandedByTheEndOfItsOperation:
    """The old end cancelled the drafts with their deferred changes, and
    counted a deferred removal as the meter already leaving."""

    @staticmethod
    async def _old_end(db_session, tmp_path: Path, kind: str) -> tuple[World, ChangeModel, int]:
        world, _key = await _running_operation(db_session, tmp_path)
        if kind == "removal":
            draft = await _filed(world, _exit(world, DAY))
            change = await _defer(world, draft)
        else:
            (draft,) = [d for d in await procedures(world) if d.family == "FAKE_CHANGE"]
            change = await _defer(world, draft, ean=EAN[2])
        end = await _ended(world)
        # What the old code left: the deferral on the cancelled draft, and no
        # removal of that meter on the end (its row still leaving).
        await db_session.execute(
            text(
                "UPDATE change SET status = :deferred, payload_json = payload_json - 'excluded' "
                "WHERE id = :id"
            ),
            {"deferred": int(ChangeStatus.DEFERRED), "id": change.id},
        )
        if kind == "removal":
            await db_session.execute(
                text("DELETE FROM change WHERE id_dossier = :end AND subject_ref = :ean"),
                {"end": end.id, "ean": EAN[0]},
            )
            await db_session.execute(
                text(
                    "UPDATE regulatory_link_status SET regulatory_status = 6, valid_to = NULL, "
                    "regulatory_ref = :ref WHERE id_community = :c AND subject_ref = :ean"
                ),
                {"ref": str(draft.id), "c": world.id_community, "ean": EAN[0]},
            )
        await db_session.refresh(change)
        return world, change, end.id

    async def test_a_removal_ends_its_meter_with_the_others(self, db_session, tmp_path):
        world, change, end_id = await self._old_end(db_session, tmp_path, "removal")
        (finding,) = await _diagnose(world)
        assert (finding.action, finding.end) == (repair.END, end_id)

        result = await _run(world, apply=True)

        assert result.ends_finished == 1
        await db_session.refresh(change)
        assert change.status == ChangeStatus.EXCLUDED
        filed = [c for c in await changes(world, end_id) if c.subject_ref == EAN[0]]
        assert [(c.kind, c.status) for c in filed] == [("meter_removed", ChangeStatus.APPLIED)]
        end = await dossier(world, end_id)
        last_day = end.effective_date - datetime.timedelta(days=1)
        rows = {r["subject_ref"]: r for r in await _rows(world)}
        for ean in EAN[:2]:
            assert (rows[ean]["regulatory_status"], rows[ean]["valid_to"]) == (
                int(RegulatoryStatus.ENDED),
                last_day,
            )
        assert await _diagnose(world) == []

    async def test_an_addition_is_excluded(self, db_session, tmp_path):
        world, change, _end_id = await self._old_end(db_session, tmp_path, "addition")

        await _run(world, apply=True)

        await db_session.refresh(change)
        assert change.status == ChangeStatus.EXCLUDED
        assert change.payload_json["excluded"]["reason"] == "operation_ended"
        rows = {r["subject_ref"]: r for r in await _rows(world)}
        assert rows[EAN[2]]["regulatory_status"] == int(RegulatoryStatus.WITHDRAWN)


class TestAPhantomRemoval:
    """The old code filed the take-back of a deferred addition beside it."""

    @staticmethod
    async def _pair(world: World) -> tuple[DossierModel, ChangeModel, ChangeModel]:
        draft = await _filed(world, _entry(world, ENTERS))
        addition = await _defer(world, draft)
        removal = ChangeModel(
            id_community=world.id_community,
            id_sharing_operation=world.operation,
            kind="meter_removed",
            subject_type=1,
            subject_ref=EAN[0],
            payload_json={"ean": EAN[0], "effective_date": ENTERS.isoformat()},
            source_event_id=None,
            procedure_code="FAKE_CHANGE",
            status=int(ChangeStatus.ATTACHED),
            id_dossier=draft.id,
            detected_at=NOW,
        )
        world.session.add(removal)
        await world.session.flush()
        await _sync(world, draft.id)
        return draft, addition, removal

    async def _statuses(self, world: World, *rows: ChangeModel) -> list[int]:
        for row in rows:
            await world.session.refresh(row)
        return [row.status for row in rows]

    async def test_the_meter_in_the_operation_its_removal_is_excluded(self, db_session):
        world = await make_world(db_session)
        _draft, addition, removal = await self._pair(world)
        await add_meter(world, EAN[0], start=DAY)

        await _run(world, apply=True)

        assert await self._statuses(world, addition, removal) == [
            ChangeStatus.DEFERRED,
            ChangeStatus.EXCLUDED,
        ]
        assert await _diagnose(world) == []

    async def test_the_meter_gone_and_never_told_both_are_excluded(self, db_session):
        world = await make_world(db_session)
        draft, addition, removal = await self._pair(world)

        await _run(world, apply=True)

        assert await self._statuses(world, addition, removal) == [
            ChangeStatus.EXCLUDED,
            ChangeStatus.EXCLUDED,
        ]
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    @staticmethod
    def _phantom(world: World, draft: DossierModel) -> ChangeModel:
        removal = ChangeModel(
            id_community=world.id_community,
            id_sharing_operation=world.operation,
            kind="meter_removed",
            subject_type=1,
            subject_ref=EAN[0],
            payload_json={"ean": EAN[0], "effective_date": ENTERS.isoformat()},
            source_event_id=None,
            procedure_code="FAKE_CHANGE",
            status=int(ChangeStatus.ATTACHED),
            id_dossier=draft.id,
            detected_at=NOW + 30 * ONE,
        )
        world.session.add(removal)
        return removal

    async def test_the_meter_gone_and_known_its_removal_stays(self, db_session):
        """The GRD has the meter (its entry in force): the removal is real."""
        world = await make_world(db_session)
        await _active(world)
        # The entry announced again (old code: deferred, then taken back beside it).
        draft = await _filed(world, _exit(world, DAY + 7 * ONE, ean=EAN[1]))
        addition = ChangeModel(
            id_community=world.id_community,
            id_sharing_operation=world.operation,
            kind="meter_added",
            subject_type=1,
            subject_ref=EAN[0],
            payload_json={"ean": EAN[0], "effective_date": ENTERS.isoformat()},
            source_event_id=None,
            procedure_code="FAKE_CHANGE",
            status=int(ChangeStatus.DEFERRED),
            id_dossier=draft.id,
            detected_at=NOW + 30 * ONE,
        )
        world.session.add(addition)
        await world.session.flush()
        removal = self._phantom(world, draft)
        await world.session.flush()

        await _run(world, apply=True)

        assert await self._statuses(world, addition, removal) == [
            ChangeStatus.EXCLUDED,
            ChangeStatus.ATTACHED,
        ]

    async def test_a_removal_already_told_makes_both_phantoms(self, db_session):
        """Its exit already sent to the GRD: the meter comes back (deferred), and
        the removal beside it would tell the GRD a second time."""
        world = await make_world(db_session)
        await _active(world)
        exit_draft = await _filed(world, _exit(world, DAY + 7 * ONE))
        await _step(world, exit_draft, "ready")
        await _step(world, exit_draft, "sent")
        later = await _filed(world, _entry(world, ENTERS, at=NOW + 30 * ONE))
        addition = await _defer(world, later)
        removal = self._phantom(world, later)
        await world.session.flush()

        await _run(world, apply=True)

        assert await self._statuses(world, addition, removal) == [
            ChangeStatus.EXCLUDED,
            ChangeStatus.EXCLUDED,
        ]

    async def test_an_entry_moved_to_a_later_day_stays_deferred_on_that_day(self, db_session):
        """The old code: an entry on D, deferred, moved to D' (or its record
        deleted and added again): it filed the removal on D beside the
        deferred entry and skipped the entry on D'. The CRM has the meter from
        D' on: the entry stays, deferred, on D'."""
        world = await make_world(db_session)
        _draft, addition, removal = await self._pair(world)
        moved_to = ENTERS + 28 * ONE
        await add_meter(world, EAN[0], start=moved_to)

        result = await _run(world, apply=True)

        assert await self._statuses(world, addition, removal) == [
            ChangeStatus.DEFERRED,
            ChangeStatus.EXCLUDED,
        ]
        assert [(f.action, f.moved_to) for f in result.findings] == [(repair.MOVE, moved_to)]
        assert addition.payload_json["effective_date"] == moved_to.isoformat()
        assert addition.payload_json["deferred"]["by"] == "manager-1"
        assert await _diagnose(world) == []

    async def test_a_pair_followed_by_a_later_change_is_left_to_a_person(self, db_session):
        """A move filed after the pair (the meter out later on) reads the meter
        as the pair left it: undoing either half under it would contradict it,
        so the repair lists it and touches nothing (third review, B10)."""
        world = await make_world(db_session)
        draft, addition, removal = await self._pair(world)
        await add_meter(world, EAN[0], start=DAY)
        later = ChangeModel(
            id_community=world.id_community,
            id_sharing_operation=world.operation,
            kind="meter_removed",
            subject_type=1,
            subject_ref=EAN[0],
            payload_json={"ean": EAN[0], "effective_date": (ENTERS + 40 * ONE).isoformat()},
            source_event_id=None,
            procedure_code="FAKE_CHANGE",
            status=int(ChangeStatus.ATTACHED),
            id_dossier=draft.id,
            detected_at=NOW + 30 * ONE,
        )
        world.session.add(later)
        await world.session.flush()

        result = await _run(world, apply=True)

        assert [(f.query, f.change, f.action) for f in result.findings] == [
            ("phantom", removal.id, repair.PERSON)
        ]
        assert await self._statuses(world, addition, removal, later) == [
            ChangeStatus.DEFERRED,
            ChangeStatus.ATTACHED,
            ChangeStatus.ATTACHED,
        ]

    async def test_two_dates_are_two_moves_and_are_left_alone(self, db_session):
        world = await make_world(db_session)
        draft = await _filed(world, _entry(world, ENTERS))
        await _defer(world, draft)
        await _filed(world, _exit(world, ENTERS + 7 * ONE))

        assert await _diagnose(world) == []


class TestEnteringOn:
    """``EngineCrmRead.entering_on``: the first day on or after ``since`` the
    CRM has the meter in the operation (what the repair moves an entry to)."""

    async def test_a_meter_that_enters_leaves_and_comes_back(self, db_session):
        world = await make_world(db_session)
        enters, leaves, back = DAY + 10 * ONE, DAY + 40 * ONE, DAY + 70 * ONE
        await add_meter(world, EAN[0], start=enters, end=leaves)
        await add_meter(world, EAN[0], start=back)
        elsewhere = await create_sharing_operation(
            db_session, id_community=world.id_community, name="Op Nord"
        )
        await add_meter(world, EAN[0], start=leaves + ONE, end=back - ONE, operation=elsewhere)
        crm = SqlEngineCrmRead(world.session)

        async def on(since: datetime.date) -> datetime.date | None:
            found: datetime.date | None = await crm.entering_on(
                world.id_community, world.operation, EAN[0], since=since
            )
            return found

        assert await on(enters - 5 * ONE) == enters
        assert await on(enters + 3 * ONE) == enters + 3 * ONE
        assert await on(leaves + ONE) == back
        assert await on(back + 9 * ONE) == back + 9 * ONE
        assert await crm.entering_on(world.id_community, elsewhere, EAN[0], since=back) is None


class TestTheCommandLine:
    async def test_two_communities_in_one_run(self, db_session):
        first = await make_world(db_session)
        second = await make_world(db_session, plugin=first.plugin)
        for world in (first, second):
            await _deferred_entry(world)
        await db_session.commit()

        results = await run(
            db_session,
            db_session,
            first.registry,
            communities=[first.id_community, second.id_community],
            apply=True,
            now=NOW,
            region_of=lambda _code: 1,
        )

        assert [(r.id_community, len(r.findings), r.applied) for r in results] == [
            (first.id_community, 1, True),
            (second.id_community, 1, True),
        ]
        for world in (first, second):
            assert await _diagnose(world) == []

    async def test_a_held_lock_makes_it_wait(self, db_session, test_engine):
        await db_session.execute(
            text("SELECT pg_advisory_lock(:k)"), {"k": _JOBS_ADVISORY_LOCK_KEY}
        )
        try:
            ran = await _main([], False, {}, engine=test_engine)
        finally:
            await db_session.execute(
                text("SELECT pg_advisory_unlock(:k)"), {"k": _JOBS_ADVISORY_LOCK_KEY}
            )

        assert ran is False


@pytest.mark.parametrize(
    ("argv", "expected", "ran"),
    [
        ([], ([], False), True),
        (["--apply", "--community", "3", "--community", "4"], ([3, 4], True), True),
        (["--apply"], ([], True), False),
    ],
)
def test_the_flags_and_the_exit_code(monkeypatch, argv, expected, ran):
    seen = []

    async def fake_main(communities, apply, registry):
        seen.append((list(communities), apply))
        return ran

    monkeypatch.setattr(repair_stranded, "_main", fake_main)
    monkeypatch.setattr(repair_stranded, "configure_logging", lambda: None, raising=False)

    code = repair_stranded.main(argv)

    assert seen == [expected]
    assert code == (0 if ran else 1)
