"""``shared.audit_outbox``: an audit line of the worker is written in the core
once, whatever crashes between the two databases."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.audit_log import AuditActions
from engine.contracts import build_registry
from engine.filing import FilingNote
from engine.routing import RoutingResult
from regulators.cwape.plugin import CwapePlugin
from shared import audit_outbox
from shared.const import EventOutcome
from shared.models.local_models import AuditOutboxModel, ChangeModel, ProcessedEventModel
from tests.conftest import Sessions
from tests.engine.world import NOW, World, make_world
from tests.factories.subscription_factory import create_community
from tests.test_core_events_worker import TestADeferredChangeMovedInTheCrm as Deferred
from tests.test_core_events_worker import _audited, _body, _moved, _process
from worker import core_events
from worker.engine_jobs import run_daily_jobs

CARRIED = AuditActions.CHANGE_DEFERRAL_CARRIED


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session, plugin=CwapePlugin())


async def _waiting(world: World) -> int:
    return int(await world.session.scalar(select(func.count()).select_from(AuditOutboxModel)) or 0)


async def _deferral_moved(world: World) -> bytes:
    """Files the deferred entry and its take-back; returns the last event,
    whose filing carries the deferral and is audited."""
    await Deferred._deferred_entry(world)
    correction = str(uuid.uuid4())
    await _process(
        world,
        _moved(
            world,
            "operation.meter_removed",
            "2027-01-04",
            correction=correction,
            reason="configuration_deleted",
        ),
    )
    return _moved(
        world,
        "operation.meter_added",
        "2027-02-01",
        correction=correction,
        reason="configuration",
    )


async def test_written_at_once_and_cleared(world):
    assert await _process(world, await _deferral_moved(world)) == core_events.FILED

    assert len(await _audited(world, CARRIED)) == 1
    assert await _waiting(world) == 0


async def test_a_crash_before_the_core_has_it(world, monkeypatch):
    """The worker dies after the local commit. The event comes back a
    duplicate, and the line is written then, once."""
    last = await _deferral_moved(world)
    with monkeypatch.context() as dying:

        async def dies(*_a, **_kw):
            raise SystemExit

        dying.setattr(audit_outbox, "flush", dies)
        with pytest.raises(SystemExit):
            await _process(world, last)
    assert (await _audited(world, CARRIED), await _waiting(world)) == ([], 1)

    assert await _process(world, last) == core_events.DUPLICATE
    # The event that came back wrote it, whichever it is.
    assert await audit_outbox.flush(world.session, world.session) == (0, 0, 0)

    (line,) = await _audited(world, CARRIED)
    change = await world.session.get(ChangeModel, line["payload"]["change"])
    assert (line["entity_type"], line["entity_id"]) == ("dossier", str(change.id_dossier))
    assert await _waiting(world) == 0


async def test_a_crash_before_it_is_cleared(world):
    """The core has the line and the outbox still: the next flush writes no
    second one."""
    last = await _deferral_moved(world)
    await _process(world, last)
    ((key, action, payload),) = (
        await world.session.execute(
            text("SELECT idempotency_key, action, payload FROM audit_log WHERE action = :a"),
            {"a": CARRIED},
        )
    ).tuples()
    audit_outbox.stage(
        world.session,
        id_community=world.id_community,
        key=key,
        action=action,
        entity_type="dossier",
        entity_id="1",
        payload=payload,
    )
    await world.session.flush()

    assert await audit_outbox.flush(world.session, world.session) == (1, 0, 0)

    assert len(await _audited(world, CARRIED)) == 1
    assert await _waiting(world) == 0


async def test_the_daily_job_writes_what_is_left(world):
    audit_outbox.stage(
        world.session,
        id_community=world.id_community,
        key=audit_outbox.key_of(uuid.uuid4(), CARRIED, 1),
        action=CARRIED,
        entity_type="dossier",
        entity_id="1",
        payload={"change": 1},
    )
    await world.session.flush()

    await run_daily_jobs(
        registry=world.registry, local_session=world.session, crm_session=world.session
    )

    assert len(await _audited(world, CARRIED)) == 1
    assert await _waiting(world) == 0


async def test_a_line_whose_community_is_gone_does_not_block_the_others(world, caplog):
    for community in (world.id_community + 999_999, world.id_community):
        audit_outbox.stage(
            world.session,
            id_community=community,
            key=audit_outbox.key_of(uuid.uuid4(), CARRIED, 1),
            action=CARRIED,
            entity_type="dossier",
            entity_id="1",
            payload={},
        )
    await world.session.flush()

    assert await audit_outbox.flush(world.session, world.session) == (1, 1, 0)

    assert len(await _audited(world, CARRIED)) == 1
    assert await _waiting(world) == 0
    assert not caplog.records


async def test_a_line_the_core_refuses_otherwise_is_logged_whole(world, caplog):
    await world.session.execute(
        text("ALTER TABLE audit_log ADD CONSTRAINT ck_of_the_test CHECK (entity_id <> 'refused')")
    )
    for entity in ("refused", "1"):
        audit_outbox.stage(
            world.session,
            id_community=world.id_community,
            key=audit_outbox.key_of(uuid.uuid4(), CARRIED, 1),
            action=CARRIED,
            entity_type="dossier",
            entity_id=entity,
            payload={"change": 41},
        )
    await world.session.flush()

    assert await audit_outbox.flush(world.session, world.session) == (1, 0, 1)

    assert [line["entity_id"] for line in await _audited(world, CARRIED)] == ["1"]
    assert await _waiting(world) == 0
    (record,) = caplog.records
    assert record.levelname == "ERROR"
    for said in ("ck_of_the_test", CARRIED, "refused", '{"change": 41}'):
        assert said in record.getMessage()


async def test_a_core_that_is_down_keeps_the_line_until_the_next_event(world, monkeypatch, caplog):
    audit_outbox.stage(
        world.session,
        id_community=world.id_community,
        key=audit_outbox.key_of(uuid.uuid4(), CARRIED, 1),
        action=CARRIED,
        entity_type="dossier",
        entity_id="1",
        payload={},
    )
    await world.session.commit()

    async def down(*_a, **_kw):
        raise ConnectionError

    with monkeypatch.context() as outage:
        outage.setattr(audit_outbox, "_write", down)
        assert await audit_outbox.flush(world.session, world.session) == (0, 0, 0)
    assert await _waiting(world) == 1
    (record,) = caplog.records
    assert (record.levelname, record.exc_info) == ("WARNING", None)

    # An event that audits nothing itself, nor files anything.
    assert await _process(world, _body(world, "community.nothing_here")) == core_events.SKIPPED
    assert len(await _audited(world, CARRIED)) == 1
    assert await _waiting(world) == 0


async def test_a_core_without_the_key_yet_fails_no_event(world, caplog):
    """The annexe started before crm-backend's script: the event is filed all
    the same, its line waits, and the flush says so once."""
    last = await _deferral_moved(world)
    await world.session.execute(text("ALTER TABLE audit_log DROP COLUMN idempotency_key"))
    await world.session.commit()
    caplog.clear()

    assert await _process(world, last) == core_events.FILED

    assert (await _audited(world, CARRIED), await _waiting(world)) == ([], 1)
    (record,) = caplog.records
    assert record.levelname == "WARNING"
    assert "idempotency_key" in record.getMessage()


class TestTwoDatabases:
    """The annexe's database and the core's on a connection each
    (``two_databases``)."""

    @pytest.fixture
    def sessions(self, two_databases: Sessions) -> Sessions:
        return two_databases

    @staticmethod
    async def _file_one(sessions: Sessions, monkeypatch) -> tuple[int, str]:
        """An event whose filing carries a deferral, by the worker's own path
        but for the filing; its community and what the worker answers."""
        factory, core = sessions
        monkeypatch.setattr(core_events, "AsyncSessionLocalFactory", factory)
        monkeypatch.setattr(core_events, "AsyncSessionCRMFactory", core)
        async with core() as crm:
            community = (await create_community(crm)).id
            await crm.commit()
        note = FilingNote("deferral_carried", id_dossier=7, payload={"change": 41})

        async def filed(*_a, **_kw):
            return RoutingResult(EventOutcome.ROUTED, notes=(note,))

        monkeypatch.setattr(core_events, "route_event", filed)
        body = {
            "event_id": str(uuid.uuid4()),
            "event_type": "operation.meter_added",
            "schema_version": 1,
            "occurred_at": NOW.isoformat(),
            "id_community": community,
            "aggregate": {"type": "operation", "id": "1"},
            "payload": {},
        }
        outcome = await core_events.process_core_event(
            json.dumps(body).encode(), registry=build_registry([CwapePlugin()])
        )
        return community, outcome

    @staticmethod
    async def _lines(sessions: Sessions, community: int) -> tuple[int, int]:
        """(waiting in the annexe, written in the core)"""
        factory, core = sessions
        async with factory() as local, core() as crm:
            waiting = await local.scalar(select(func.count()).select_from(AuditOutboxModel))
            written = await crm.scalar(
                text("SELECT count(*) FROM audit_log WHERE id_community = :c"), {"c": community}
            )
            return int(waiting or 0), int(written or 0)

    async def test_the_line_goes_from_one_to_the_other(self, sessions, monkeypatch):
        community, outcome = await self._file_one(sessions, monkeypatch)

        assert outcome == core_events.FILED
        assert await self._lines(sessions, community) == (0, 1)

    async def test_a_core_that_fails_at_its_commit_loses_nothing(self, sessions, monkeypatch):
        """Staged in the annexe's database, and there until the core committed."""
        factory, core = sessions

        class Failing(AsyncSession):
            async def commit(self) -> None:
                raise ConnectionError("the core went away")

        with monkeypatch.context() as outage:
            real = audit_outbox.flush

            async def flush(local, crm):
                async with async_sessionmaker(class_=Failing, **core.kw)() as failing:
                    return await real(local, failing)

            outage.setattr(audit_outbox, "flush", flush)
            community, outcome = await self._file_one(sessions, outage)
        assert outcome == core_events.FILED
        assert await self._lines(sessions, community) == (1, 0)

        async with factory() as local, core() as crm:
            assert await audit_outbox.flush(local, crm) == (1, 0, 0)
        assert await self._lines(sessions, community) == (0, 1)


async def test_an_event_that_fails_leaves_no_line(world, monkeypatch):
    """Staged in the transaction of the change: undone with it."""
    last = await _deferral_moved(world)
    real = core_events._stage_audits

    def then_fails(local, event, result):
        real(local, event, result)
        raise ConnectionError

    monkeypatch.setattr(core_events, "_stage_audits", then_fails)
    before = await world.session.scalar(select(func.count()).select_from(ProcessedEventModel))

    with pytest.raises(ConnectionError):
        async with world.session.begin_nested():
            await _process(world, last)

    assert await _waiting(world) == 0
    assert (
        await world.session.scalar(select(func.count()).select_from(ProcessedEventModel)) == before
    )


def test_the_longest_key_fits_the_core_s_column():
    actions = [CARRIED, AuditActions.CHANGE_DEFERRAL_LOST]
    longest = max(len(audit_outbox.key_of(uuid.uuid4(), a, 2**31 - 1)) for a in actions)
    assert longest <= 128
