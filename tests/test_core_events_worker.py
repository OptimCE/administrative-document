"""worker.core_events: the consumer of the core's events, and its ack matrix."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from core.audit_log import AuditActions
from engine.contracts import build_registry
from engine.routing import DuplicateEventError, route_event
from ports.core_effects import EffectConflictError
from ports.core_effects_sqlalchemy import SqlCoreEffects
from regulators.cwape.plugin import CwapePlugin
from regulators.testing.fake import FakeRegulator
from shared.const import CORE_EVENTS_SUBJECT, ChangeStatus, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel, ProcessedEventModel
from tests.conftest import create_sharing_operation
from tests.engine.world import EAN, NOW, World, make_world
from tests.fake_jetstream import FakeJetStream
from worker import core_events


def _body(world, event_type: str = "operation.meter_added", **changes) -> bytes:
    envelope = {
        "event_id": "6a1d1f5e-0d3b-4a5c-9f7e-1b2c3d4e5f60",
        "event_type": event_type,
        "schema_version": 1,
        "occurred_at": NOW.isoformat(),
        "id_community": world.id_community,
        "aggregate": {"type": "operation", "id": str(world.operation)},
        "payload": {"ean": EAN[0], "id_member": 5, "grd": "ORES"},
    }
    envelope.update(changes)
    return json.dumps(envelope).encode()


async def _world(db_session, **kw):
    # A real plugin: the worker resolves the region from regulators.json, which
    # knows BE-WAL-CWAPE and not the fake.
    return await make_world(db_session, plugin=CwapePlugin(), **kw)


async def _process(world, data: bytes) -> str:
    return await core_events.process_core_event(
        data, registry=world.registry, local_session=world.session, crm_session=world.session
    )


class TestProcessing:
    async def test_files_an_event(self, db_session):
        world = await _world(db_session)
        assert await _process(world, _body(world)) == core_events.FILED

    async def test_a_replay_is_a_duplicate(self, db_session):
        world = await _world(db_session)
        await _process(world, _body(world))
        assert await _process(world, _body(world)) == core_events.DUPLICATE

    async def test_an_event_it_files_nothing_for_is_skipped(self, db_session):
        world = await _world(db_session, active=False)
        assert await _process(world, _body(world)) == core_events.SKIPPED

    @pytest.mark.parametrize(
        "data",
        [b"not json", b"[]", json.dumps({"schema_version": 2}).encode()],
    )
    async def test_an_unreadable_envelope_is_poison(self, db_session, data):
        world = await _world(db_session)
        assert await _process(world, data) == core_events.POISON

    async def test_a_meter_event_without_its_meter_is_poison(self, db_session):
        world = await _world(db_session)
        assert await _process(world, _body(world, payload={})) == core_events.POISON


async def _episodes(world) -> list[tuple]:
    rows = await world.session.execute(
        text(
            "SELECT subject_ref, regulatory_status FROM regulatory_link_status "
            "WHERE id_community = :c"
        ),
        {"c": world.id_community},
    )
    return [tuple(row) for row in rows]


def _moved(
    world, event_type: str, day: str, *, correction: str | None, reason: str, **more
) -> bytes:
    payload = {
        "ean": EAN[0],
        "id_member": 5,
        "grd": "ORES",
        "effective_date": day,
        "reason": reason,
        **({"correction_id": correction} if correction else {}),
        **more,
    }
    return _body(world, event_type, event_id=str(uuid.uuid4()), payload=payload)


async def _drafts_of(world) -> list[DossierModel]:
    """The community's PARTAGE_MODIF procedures, as they are now."""
    return list(
        await world.session.scalars(
            select(DossierModel)
            .where(
                DossierModel.id_community == world.id_community,
                DossierModel.family == "PARTAGE_MODIF",
            )
            .order_by(DossierModel.id)
            .execution_options(populate_existing=True)
        )
    )


async def _audited(world, action: str) -> list[dict]:
    rows = await world.session.execute(
        text(
            "SELECT entity_type, entity_id, payload FROM audit_log "
            "WHERE id_community = :c AND action = :a ORDER BY id"
        ),
        {"c": world.id_community, "a": action},
    )
    return [dict(row._mapping) for row in rows]


class TestADeferredChangeMovedInTheCrm:
    """The worker audits what filing reports, once it has committed: a
    deferral carried through a move (one correction_id), or lost (none)."""

    @staticmethod
    async def _deferred_entry(world) -> None:
        assert (
            await _process(
                world,
                _moved(
                    world,
                    "operation.meter_added",
                    "2027-01-04",
                    correction=None,
                    reason="configuration",
                ),
            )
            == core_events.FILED
        )
        await world.session.execute(
            text(
                "UPDATE change SET status = :deferred, "
                "payload_json = payload_json || CAST(:mark AS jsonb) WHERE id_community = :c"
            ),
            {
                "deferred": int(ChangeStatus.DEFERRED),
                "mark": json.dumps({"deferred": {"by": "manager-1", "at": "2026-11-03"}}),
                "c": world.id_community,
            },
        )

    @pytest.mark.parametrize(
        ("correction", "action", "status"),
        [
            (
                "5d0c5b1e-0d3b-4a5c-9f7e-1b2c3d4e5f61",
                AuditActions.CHANGE_DEFERRAL_CARRIED,
                ChangeStatus.DEFERRED,
            ),
            (None, AuditActions.CHANGE_DEFERRAL_LOST, ChangeStatus.ATTACHED),
        ],
    )
    async def test_its_move_is_audited(self, db_session, correction, action, status):
        world = await _world(db_session)
        await self._deferred_entry(world)

        for event_type, day, reason in (
            ("operation.meter_removed", "2027-01-04", "configuration_deleted"),
            ("operation.meter_added", "2027-02-01", "configuration"),
        ):
            outcome = await _process(
                world, _moved(world, event_type, day, correction=correction, reason=reason)
            )
            assert outcome == core_events.FILED

        (back,) = (
            await world.session.scalars(
                select(ChangeModel).where(
                    ChangeModel.id_community == world.id_community,
                    ChangeModel.status.in_(
                        (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))
                    ),
                )
            )
        ).all()
        await world.session.refresh(back)
        assert (back.payload_json["effective_date"], back.status) == ("2027-02-01", status)
        (row,) = await _audited(world, action)
        assert (row["entity_type"], row["entity_id"]) == ("dossier", str(back.id_dossier))
        assert row["payload"]["change"] == back.id
        assert row["payload"]["correction_id"] == correction
        assert row["payload"]["deferred"] == {"by": "manager-1", "at": "2026-11-03"}


class TestTheBadges:
    async def test_a_filed_meter_shows_to_notify_in_the_core(self, db_session):
        world = await _world(db_session)

        assert await _process(world, _body(world)) == core_events.FILED

        assert await _episodes(world) == [(EAN[0], int(RegulatoryStatus.TO_NOTIFY))]

    async def test_a_core_that_refuses_the_badge_does_not_undo_the_filing(
        self, db_session, monkeypatch
    ):
        world = await _world(db_session)

        async def refuse(self, *_a, **_kw):
            raise EffectConflictError([EAN[0]])

        monkeypatch.setattr(SqlCoreEffects, "apply", refuse)

        assert await _process(world, _body(world)) == core_events.FILED

        (dossier,) = (
            await world.session.scalars(
                select(DossierModel).where(
                    DossierModel.id_community == world.id_community,
                    DossierModel.family == "PARTAGE_MODIF",
                )
            )
        ).all()
        await world.session.refresh(dossier)
        assert dossier.effect_error_json["kind"] == "sync"
        assert dossier.effect_error_json["subjects"] == [EAN[0]]
        assert await _episodes(world) == []


class TestTheCoreIsToldOfACorrectionOnce:
    """An entry on 4 January, sent, moved to 1 February: two events."""

    @pytest.fixture
    async def told(self, monkeypatch) -> list[tuple[int, ...]]:
        """The procedures of each sync."""
        calls: list[tuple[int, ...]] = []
        real = core_events.sync

        async def sync(*args, **kwargs):
            calls.append(tuple(args[6]))
            return await real(*args, **kwargs)

        monkeypatch.setattr(core_events, "sync", sync)
        return calls

    @staticmethod
    async def _events(db_session, *, flagged: bool):
        world = await _world(db_session)
        await _process(
            world,
            _moved(
                world,
                "operation.meter_added",
                "2027-01-04",
                correction=None,
                reason="configuration",
            ),
        )
        return world, [
            _moved(
                world,
                event_type,
                day,
                correction="5d0c5b1e-0d3b-4a5c-9f7e-1b2c3d4e5f61",
                reason=reason,
                **({"correction_last": last} if flagged else {}),
            )
            for event_type, day, reason, last in (
                ("operation.meter_removed", "2027-01-04", "configuration_deleted", False),
                ("operation.meter_added", "2027-02-01", "configuration", True),
            )
        ]

    async def test_on_its_last_event(self, db_session, told):
        world, (first, last) = await self._events(db_session, flagged=True)
        before = await _episodes(world)
        told.clear()

        await _process(world, first)
        assert (told, await _episodes(world)) == ([], before)

        await _process(world, last)
        assert len(told) == 1

    async def test_after_each_from_a_core_that_does_not_say_which_is_last(self, db_session, told):
        world, events = await self._events(db_session, flagged=False)
        told.clear()

        for data in events:
            await _process(world, data)

        assert len(told) == 2

    @pytest.mark.parametrize("flagged", [True, False])
    async def test_a_worker_that_died_before_tells_it_when_the_event_comes_back(
        self, db_session, monkeypatch, told, flagged
    ):
        """Committed, not acknowledged: a duplicate, and the core untold."""
        world, (first, last) = await self._events(db_session, flagged=flagged)
        await _process(world, first)
        await world.session.execute(text("DELETE FROM regulatory_link_status"))
        with monkeypatch.context() as dying:

            async def dies(*_a, **_kw):
                raise SystemExit

            dying.setattr(core_events, "sync", dies)
            with pytest.raises(SystemExit):
                await _process(world, last)
        told.clear()

        assert await _process(world, last) == core_events.DUPLICATE
        assert len(told) == 1
        assert await _episodes(world) == [(EAN[0], int(RegulatoryStatus.TO_NOTIFY))]

        assert await _process(world, last) == core_events.DUPLICATE
        assert len(told) == 1  # once: nothing is left to tell

    async def test_an_event_in_the_middle_that_comes_back_tells_nothing(self, db_session, told):
        world, (first, _last) = await self._events(db_session, flagged=True)
        await _process(world, first)
        told.clear()

        assert await _process(world, first) == core_events.DUPLICATE
        assert told == []

    async def test_an_event_that_comes_after_its_last_one(self, db_session, told):
        """In, out and back in, in one draft, the records deleted; the first
        event of that is replayed once the correction is over."""
        world = await _world(db_session)
        days = ("2027-01-04", "2027-03-01", "2027-04-01")
        kinds = ("operation.meter_added", "operation.meter_removed", "operation.meter_added")
        for event_type, day in zip(kinds, days, strict=True):
            await _process(
                world, _moved(world, event_type, day, correction=None, reason="configuration")
            )
        late, second, last = (
            _moved(
                world,
                event_type,
                day,
                correction="5d0c5b1e-0d3b-4a5c-9f7e-1b2c3d4e5f61",
                reason="configuration_deleted",
                correction_last=day == days[0],
            )
            for event_type, day in (
                ("operation.meter_removed", days[2]),
                ("operation.meter_added", days[1]),
                ("operation.meter_removed", days[0]),
            )
        )
        await _process(world, second)
        await _process(world, last)
        told.clear()

        await _process(world, late)

        (draft,) = await _drafts_of(world)
        assert draft.status == ProcedureStatus.CANCELLED
        assert told == [(draft.id,)]
        assert {status for _ean, status in await _episodes(world)} == {
            int(RegulatoryStatus.WITHDRAWN)
        }


class TestACorrectionOfTwoOperations:
    """A meter out of one operation and into another on 1 March, moved to
    1 April: the first operation is complete one event before the other, and
    the core is told of both, once, on the last one."""

    told = TestTheCoreIsToldOfACorrectionOnce.told

    @staticmethod
    def _in(operation: int, data: bytes) -> bytes:
        aggregate = {"type": "operation", "id": str(operation)}
        return json.dumps(json.loads(data) | {"aggregate": aggregate}).encode()

    async def _correction(self, db_session) -> tuple[World, list[bytes]]:
        """Its events: into the other taken back, out of the first taken back,
        out of the first (its last one), into the other (its last one)."""
        world = await _world(db_session)
        other = await create_sharing_operation(
            db_session, id_community=world.id_community, name="Op Nord"
        )
        added, removed = "operation.meter_added", "operation.meter_removed"
        for operation, event_type, day in (
            (world.operation, added, "2027-01-04"),
            (world.operation, removed, "2027-03-01"),
            (other, added, "2027-03-01"),
        ):
            data = _moved(world, event_type, day, correction=None, reason="configuration")
            await _process(world, self._in(operation, data))
        return world, [
            self._in(
                operation,
                _moved(
                    world,
                    event_type,
                    day,
                    correction="5d0c5b1e-0d3b-4a5c-9f7e-1b2c3d4e5f61",
                    reason=reason,
                    correction_last=last,
                ),
            )
            for operation, event_type, day, reason, last in (
                (other, removed, "2027-03-01", "configuration_deleted", False),
                (world.operation, added, "2027-03-01", "configuration_deleted", False),
                (world.operation, removed, "2027-04-01", "configuration", True),
                (other, added, "2027-04-01", "configuration", True),
            )
        ]

    @staticmethod
    async def _left(world: World) -> list[list[int]]:
        """What the events filed have yet to tell the core."""
        rows = await world.session.execute(
            text(
                "SELECT to_sync FROM processed_event WHERE id_community = :c "
                "AND to_sync IS NOT NULL ORDER BY processed_at"
            ),
            {"c": world.id_community},
        )
        return [list(row.to_sync) for row in rows]

    async def test_the_core_is_told_once_on_the_last_event(self, db_session, told):
        world, events = await self._correction(db_session)
        before = await _episodes(world)
        told.clear()

        for data in events[:3]:
            await _process(world, data)
        assert (told, await _episodes(world)) == ([], before)

        await _process(world, events[3])
        drafts = {draft.id for draft in await _drafts_of(world)}
        assert len(drafts) == 2
        assert [set(call) for call in told] == [drafts]

    async def test_the_first_one_s_last_event_comes_back_before_the_other_s(self, db_session, told):
        """Committed, not acknowledged: what it holds is for the other's."""
        world, events = await self._correction(db_session)
        for data in events[:3]:
            await _process(world, data)
        before, held = await _episodes(world), await self._left(world)
        told.clear()

        assert await _process(world, events[2]) == core_events.DUPLICATE
        assert (told, await _episodes(world)) == ([], before)
        assert await self._left(world) == held != []

        await _process(world, events[3])
        assert len(told) == 1
        assert set(held[0]) < set(told[0])
        for data in events:  # nothing is left to tell
            assert await _process(world, data) == core_events.DUPLICATE
        assert len(told) == 1

    async def test_so_does_one_replayed_after_it(self, db_session, told):
        """An event of the first operation set aside, then replayed after its
        last one, the other still midway: it completes it again, and waits."""
        world, (first, late, last, others_last) = await self._correction(db_session)
        for data in (first, last, late):
            await _process(world, data)
        told.clear()

        assert await _process(world, late) == core_events.DUPLICATE
        assert told == []

        await _process(world, others_last)
        assert len(told) == 1
        assert await self._left(world) == []

    async def test_what_the_first_one_left_is_told_with_the_other_s(self, db_session, told):
        """Whichever procedures it is of: what the tidying files again carries
        no correction."""
        world, events = await self._correction(db_session)
        for data in events[:3]:
            await _process(world, data)
        apart = await world.session.scalar(
            select(DossierModel.id).where(
                DossierModel.id_community == world.id_community,
                DossierModel.id.not_in([draft.id for draft in await _drafts_of(world)]),
            )
        )
        await world.session.execute(
            text(
                "UPDATE processed_event SET to_sync = to_sync || CAST(:id AS integer) "
                "WHERE id_community = :c AND to_sync IS NOT NULL"
            ),
            {"id": apart, "c": world.id_community},
        )
        world.session.expire_all()
        told.clear()

        await _process(world, events[3])

        (call,) = told
        assert apart in call


class TestItsOwnSessions:
    """As in production: a session of each database, opened and closed for the
    event."""

    @pytest.fixture
    async def world(self, two_databases, monkeypatch) -> World:
        factory, core = two_databases
        monkeypatch.setattr(core_events, "AsyncSessionLocalFactory", factory)
        monkeypatch.setattr(core_events, "AsyncSessionCRMFactory", core)
        async with factory() as local, core() as crm:
            world = await make_world(crm, plugin=CwapePlugin(), local=local)
            await local.commit()
            await crm.commit()
        return world

    @staticmethod
    async def _committed(two_databases, world: World) -> tuple[int, list, list]:
        """The changes filed, what each event has yet to tell, the badges."""
        factory, core = two_databases
        async with factory() as local, core() as crm:
            filed = await local.scalar(select(func.count()).select_from(ChangeModel))
            left = await local.scalars(select(ProcessedEventModel.to_sync))
            return int(filed or 0), list(left), await _episodes(replace(world, session=crm))

    async def test_what_a_dead_worker_left_is_told_when_the_event_comes_back(
        self, two_databases, world, monkeypatch
    ):
        data = _body(world)
        with monkeypatch.context() as dying:

            async def dies(*_a, **_kw):
                raise SystemExit

            dying.setattr(core_events, "sync", dies)
            with pytest.raises(SystemExit):
                await core_events.process_core_event(data, registry=world.registry)
        filed, (left,), badges = await self._committed(two_databases, world)
        assert left
        assert badges == []

        outcome = await core_events.process_core_event(data, registry=world.registry)

        assert outcome == core_events.DUPLICATE
        badge = (EAN[0], int(RegulatoryStatus.TO_NOTIFY))
        assert await self._committed(two_databases, world) == (filed, [None], [badge])

    async def test_an_event_another_worker_files_first_is_filed_once(
        self, two_databases, world, monkeypatch
    ):
        """Both read it as new; this one is told once it has filed it too."""
        data = _body(world)
        await core_events.process_core_event(data, registry=world.registry)
        before = await self._committed(two_databases, world)

        async def beaten(event, **databases):
            await route_event(replace(event, event_id=uuid.uuid4()), **databases)
            raise DuplicateEventError(str(event.event_id))

        monkeypatch.setattr(core_events, "route_event", beaten)
        outcome = await core_events.process_core_event(data, registry=world.registry)

        assert outcome == core_events.DUPLICATE
        assert await self._committed(two_databases, world) == before


class _Msg:
    def __init__(self, delivered: int = 1) -> None:
        self.data = b"{}"
        self.subject = "core.evt.operation.meter_added"
        self.metadata = SimpleNamespace(num_delivered=delivered)
        self.acked = False
        self.nak_delay: float | None = None

    async def ack(self) -> None:
        self.acked = True

    async def nak(self, delay: float | None = None) -> None:
        self.nak_delay = delay


async def _handler(monkeypatch, outcome):
    """The subscription callback, with process_core_event replaced."""

    async def fake_process(_data, **_kw):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(core_events, "process_core_event", fake_process)
    js = FakeJetStream({"CORE_EVENTS": [CORE_EVENTS_SUBJECT]})
    parked: list[_Msg] = []

    async def on_dlq(msg):
        parked.append(msg)

    await core_events.subscribe(js, registry=build_registry([FakeRegulator()]), on_dlq=on_dlq)
    return js.subscriptions[0]["cb"], parked


class TestTheAckMatrix:
    @pytest.mark.parametrize(
        "outcome", [core_events.FILED, core_events.SKIPPED, core_events.DUPLICATE]
    )
    async def test_handled_is_acked(self, monkeypatch, outcome):
        handle, parked = await _handler(monkeypatch, outcome)
        msg = _Msg()
        await handle(msg)
        assert msg.acked
        assert parked == []

    async def test_poison_is_parked_then_acked(self, monkeypatch):
        handle, parked = await _handler(monkeypatch, core_events.POISON)
        msg = _Msg()
        await handle(msg)
        assert (msg.acked, parked) == (True, [msg])

    async def test_a_failure_is_retried_later(self, monkeypatch):
        handle, parked = await _handler(monkeypatch, RuntimeError("database down"))
        msg = _Msg(delivered=1)
        await handle(msg)
        assert (msg.acked, msg.nak_delay, parked) == (
            False,
            core_events._NAK_RETRY_DELAY_SECONDS,
            [],
        )

    async def test_the_last_delivery_is_parked(self, monkeypatch):
        handle, parked = await _handler(monkeypatch, RuntimeError("database down"))
        msg = _Msg(delivered=core_events._MAX_DELIVER)
        await handle(msg)
        assert (msg.acked, parked) == (True, [msg])


async def test_one_event_at_a_time_and_the_dlq_first():
    js = FakeJetStream({"CORE_EVENTS": [CORE_EVENTS_SUBJECT]})

    async def on_dlq(_msg):
        return None

    await core_events.subscribe(js, registry=build_registry([FakeRegulator()]), on_dlq=on_dlq)

    stored = js.stored(CORE_EVENTS_SUBJECT, core_events._DURABLE)
    assert stored.max_ack_pending == 1  # stream order, across every replica
    assert stored.max_deliver == core_events._MAX_DELIVER + 1
    assert js.subscriptions[0]["stream"] == "CORE_EVENTS"
