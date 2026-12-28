"""Every step of a meter the CRM can announce while its baseline waits for an
answer, wherever the answer falls among them (``baseline_space``).

Each shape is played by the product's own paths: the photo taken, the events
filed and the core told as the worker does it, the answer given through
``AdminService``. Then everything is signed the same day, put in force, and the
daily job runs on every day something happens. The CRM's own record of the
meter follows each act.

Oracles, for every position of the answer:

1. **the lines** of the drafts are the space's: what the GRD must be told, step
   by step, each once, none that cancels itself, nothing put off;
2. **the order**: the same lines, in the same procedures and in the same order,
   as when the answer came first (or first after what was sent before it);
3. **where the meter is**, day by day once all is in force, is the space's; no
   two rows of the meter share a day; and the rows are those of the answer given
   first, whatever was sent before it;
4. **the member** is told of each day the meter comes in, once;
5. **the badges are right at once**: after the last event, or the answer, there
   is nothing left for the daily job to write.

``MATRIX=full`` runs every shape; by default a fixed sample does.
``MATRIX_LOG=<file>`` gets one line per shape (its faults, or "ok"),
``MATRIX_ONLY=<text>`` keeps the shapes whose name contains it, ``=<file>``
those that did not pass in that log.
"""

from __future__ import annotations

import datetime
import itertools
import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import text

from api.admin.service import AdminService
from engine.baseline import Choice, ChoiceIn, ask_key, item_key
from engine.effects import arrivals, go_in_force
from engine.steps import place_of
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import DossierModel
from tests.crm_reads import rank
from tests.engine import baseline_space as space
from tests.engine.baseline_space import GONE, ONE, SINCE, TODAY, Crm, D, Shape
from tests.engine.test_baseline_asks import _asking_plugin
from tests.engine.test_corrections import _job
from tests.engine.test_effects import _answer
from tests.engine.test_known_entry import known
from tests.engine.test_moves import _entry, _exit, _in_force, _step, _sync
from tests.engine.world import (
    EAN,
    NOW,
    World,
    add_meter,
    changes,
    dossier,
    make_world,
    procedures,
    route,
    set_subscription,
)

METER = 1
WAIT = 28 * ONE  # from the signature to the effect: twenty working days
_REQUEST = "FAKE_OPENING"
HELD = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))


class _Service(AdminService):
    """The product's use cases on the day of the test."""

    def _now(self) -> datetime.datetime:
        return NOW


def _service(world: World) -> _Service:
    return _Service(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )


# -- playing a shape ----------------------------------------------------------------


async def photographed(session, tmp_path, found: str, *, request: bool, late: bool) -> World:
    """The photo is taken, the baseline asks; ``late``: the first event is to
    take it."""
    world = await make_world(session, plugin=_asking_plugin(tmp_path) if request else None)
    await add_meter(world, EAN[0], start=SINCE)
    if found != "there":
        off, on = NOW - datetime.timedelta(hours=2), NOW - datetime.timedelta(hours=1)
        since = SINCE if found == "gone" else None
        key = item_key(METER, world.operation, EAN[0])
        await _service(world).confirm_baseline(
            world.id_community, [ChoiceIn(key, Choice.ACTIVE, since)], actor="admin"
        )
        await set_subscription(world, active=False, at=off)
        await route(world, _entry(world, TODAY, ean=EAN[1], at=off))  # the period is closed
        await _record(world, Shape(found, "ended", "ahead", ()).crm())
        await set_subscription(world, active=True, at=on)
    if not late:
        await _service(world).baseline(world.id_community)
    return world


async def _record(world: World, crm: Crm) -> None:
    """The CRM's own records of the meter, as its acts leave them."""
    await world.session.execute(text("DELETE FROM meter_data WHERE ean = :e"), {"e": EAN[0]})
    if crm.erased:
        return
    for step, after in itertools.zip_longest(crm.steps, crm.steps[1:]):
        if step.direction == "in":
            end = after.day - ONE if after is not None else None
            await add_meter(world, EAN[0], start=step.day, end=end)


async def _said(world: World, shape: Shape) -> None:
    """The answer."""
    name, _, dated = shape.answer.partition("-")
    day = (SINCE if name == "active" else GONE - ONE) if dated else None
    sent = TODAY if name == "in_progress" else None
    choices = [ChoiceIn(item_key(METER, world.operation, EAN[0]), Choice(name), day, sent)]
    if shape.request:
        choices.append(ChoiceIn(ask_key("FAKE_OPENING", world.operation), Choice.NOT_NOTIFIED))
        choices.append(ChoiceIn(ask_key("FAKE_ANNOUNCE", None), Choice.ACTIVE))
    await _service(world).confirm_baseline(world.id_community, choices, actor="admin")


async def _announced(world: World, event: space.Event) -> None:
    """One event, filed, then the core told, as the worker does."""
    if event[0] in space.SENDS:
        await _posted(world, in_force=event[0] == "force")
        return
    direction, day, reason, correction, more = event
    if reason == "known":
        core_event = known(world, day=day, correction=correction, previous=more)
    else:
        build = _entry if direction == "in" else _exit
        core_event = build(world, day, reason=reason, correction=correction)
        if correction is not None:
            core_event.payload["correction_last"] = more
    result = await route(world, core_event)
    assert result.outcome in (EventOutcome.ROUTED, EventOutcome.ALREADY_REFLECTED), result
    if result.to_sync:
        await _sync(world, *result.to_sync)


async def _posted(world: World, *, in_force: bool) -> None:
    """« Marquer comme envoyé », for every draft; ``in_force``: signed four weeks
    ago, it takes effect today, and the daily job passes."""
    requests = []
    for procedure in await procedures(world):
        if procedure.status not in (int(ProcedureStatus.DRAFT), int(ProcedureStatus.READY)):
            continue
        await _sent(world, procedure)
        if in_force and procedure.family == _REQUEST:
            requests.append(procedure)
        elif in_force:
            await _signed(world, procedure, day=TODAY - WAIT)
            assert procedure.effective_date == TODAY
        await _sync(world, procedure.id)
    for procedure in requests:
        await _confirmed(world, procedure, on=TODAY)
    if in_force:
        await _job(world, TODAY)


async def _sent(world: World, procedure: DossierModel) -> None:
    if procedure.status == int(ProcedureStatus.DRAFT):
        await _step(world, procedure, "ready")
    await _step(world, procedure, "sent")


async def _confirmed(world: World, request: DossierModel, *, on: D) -> None:
    """The operation's request is in force the day it is confirmed: the core
    first (``ProcedureService.respond``)."""
    refused = await go_in_force(
        world.session,
        world.session,
        SqlEngineCrmRead(world.session),
        SqlCoreEffects(world.session),
        world.registry,
        request.id,
        effective_date=on,
        now=NOW + (on - TODAY),
        to_step="in_force",
    )
    assert refused == []


async def _signed(world: World, procedure: DossierModel, *, day: D) -> None:
    if procedure.variant == "full":
        await _answer(world, procedure, "review_ack")
    await _answer(world, procedure, "approval")
    await _answer(world, procedure, "signed_return", day=day)


async def play(world: World, shape: Shape, at: int) -> None:
    """The acts, the answer given after ``at`` events."""
    crm, told = shape.crm(), 0
    if at == 0:
        await _said(world, shape)
    for act in shape.acts:
        events = crm.do(act)
        await _record(world, crm)
        for event in events:
            await _announced(world, event)
            told += 1
            if told == at:
                await _said(world, shape)


# -- reading it ---------------------------------------------------------------------

Row = tuple[int, D | None, D | None]


@dataclass(frozen=True)
class Seen:
    """What the drafts hold, in order: (procedure, kind, day, put off); and the
    meter's rows in the core once all is in force."""

    lines: tuple[tuple, ...]
    rows: tuple[Row, ...]


async def _lines(world: World) -> tuple[tuple, ...]:
    drafts = {
        p.id: p.family
        for p in await procedures(world)
        if p.status in (int(ProcedureStatus.DRAFT), int(ProcedureStatus.READY))
    }
    held = [
        c
        for c in await changes(world)
        if c.id_dossier in drafts and c.status in HELD and c.subject_type == METER
    ]
    return tuple(
        (
            drafts[c.id_dossier or 0],
            "in" if c.kind == "meter_added" else "out",
            _day(c.payload_json.get("effective_date")),
            c.status == int(ChangeStatus.DEFERRED),
        )
        for c in sorted(held, key=lambda c: (place_of(c), c.id))
    )


def _day(value: Any) -> D | None:
    return D.fromisoformat(value) if value else None


async def _core(world: World) -> list[tuple]:
    rows = await world.session.execute(
        text(
            "SELECT id, regulatory_status, valid_from, valid_to FROM regulatory_link_status "
            "WHERE id_community = :c AND subject_ref = :e ORDER BY id"
        ),
        {"c": world.id_community, "e": EAN[0]},
    )
    return [tuple(row) for row in rows]


async def _all_in_force(world: World, days: set[D]) -> D:
    """Everything is signed on the day of the test and takes effect; the job
    then runs on each of the ``days`` still to come. The day it took effect:
    never, if all was in force before."""
    effect = D.max
    for procedure in await procedures(world):
        procedure = await dossier(world, procedure.id)
        if procedure.status in (int(ProcedureStatus.DRAFT), int(ProcedureStatus.READY)):
            await _sent(world, procedure)
        if procedure.status != int(ProcedureStatus.SENT):
            continue
        if procedure.family == _REQUEST:
            effect = TODAY + WAIT
            await _confirmed(world, procedure, on=effect)
            continue
        if procedure.step != "signed":
            await _signed(world, procedure, day=TODAY)
            effect = TODAY + WAIT
            assert procedure.effective_date == effect
        await _in_force(world, procedure, on=procedure.effective_date or TODAY)
    for day in sorted(d for d in days if d > TODAY):
        await _job(world, day)
    return effect


async def _told(world: World) -> list[D]:
    """The days a member was, or is to be, told that the meter comes in."""
    entered = [
        c
        for c in await changes(world)
        if c.kind == "meter_added"
        and c.subject_ref == EAN[0]
        and c.status == int(ChangeStatus.APPLIED)
        and c.procedure_code != "FAKE_BASELINE"  # what the GRD had: nobody is told
    ]
    crm = SqlEngineCrmRead(world.session)
    days = dict(await arrivals(world.session, crm, world.id_community, [c.id for c in entered]))
    for change in entered:
        if (mark := change.payload_json.get("told_active")) is not None:
            days[change.id] = D.fromisoformat(mark)
    return sorted(days.values())


def _days(days: Iterable[D]) -> str:
    return " ".join(str(day) for day in days) or "no day"


def _there(rows: list[tuple], day: D) -> bool:
    """Does the CRM show the meter in the operation on ``day``?"""
    return any(
        status in (int(RegulatoryStatus.ACTIVE), int(RegulatoryStatus.LEAVING), _ENDED)
        and (first is None or first <= day)
        and (last is None or day <= last)
        for _id, status, first, last in rows
    )


_ENDED = int(RegulatoryStatus.ENDED)
_GONE = (int(RegulatoryStatus.WITHDRAWN), int(RegulatoryStatus.REFUSED))


async def seen(world: World, shape: Shape, at: int, faults: list[str]) -> Seen:
    where = f"answer after {at}"
    lines = await _lines(world)
    told = sorted(((way, day) for _p, way, day, _off in lines), key=space._by_day)
    if told != shape.lines(at):
        faults.append(f"{where}: lines {_shown(told)}, not {_shown(shape.lines(at))}")
    if any(put_off for *_line, put_off in lines):
        faults.append(f"{where}: something is put off")

    before = await _core(world)
    for procedure in await procedures(world, with_baseline=True):
        await _sync(world, procedure.id)
    after = await _core(world)
    if before != after:
        faults.append(f"{where}: badges {before} left to write {after}")

    crm, _events = shape.played()
    days = {s.day for s in (*crm.steps, *crm.dropped)}
    effect = await _all_in_force(world, days)
    rows = await _core(world)
    first = TODAY if shape.sending is not None and shape.sending[0] == "force" else effect
    if (heard := await _told(world)) != (
        expected := sorted(shape.arrives(days, at, first, effect))
    ):
        faults.append(f"{where}: member told on {_days(heard)}, not {_days(expected)}")
    for day in sorted(
        {d + n * ONE for d in {*days, TODAY, first, effect} - {D.max} for n in (-1, 0)}
    ):
        if day < SINCE + space.SHIFT * ONE or day == shape.unsaid(at):
            continue
        there = shape.stands(day, at, first, effect)
        if _there(rows, day) != there:
            faults.append(f"{where}: on {day} {'out' if there else 'in'}: {_rows(rows)}")
            break
    faults += [f"{where}: {fault}" for fault in _overlaps(rows, but=shape.unsaid(at))]
    kept = [r[1:] for r in rows if r[1] not in _GONE]
    return Seen(lines, tuple(sorted(kept, key=lambda r: (r[1] or D.min, r))))


def _overlaps(rows: list[tuple], *, but: D | None) -> list[str]:
    spans = [
        (first or D.min, last or D.max) for _id, status, first, last in rows if status not in _GONE
    ]
    return [
        f"two rows on one day: {_rows(rows)}"
        for a, b in itertools.combinations(spans, 2)
        if a[0] <= b[1] and b[0] <= a[1] and not max(a[0], b[0]) == min(a[1], b[1]) == but
    ]


def _shown(lines: list[tuple]) -> str:
    return " ".join(f"{way} {day or '-'}" for way, day in lines) or "nothing"


def _rows(rows: list[tuple]) -> str:
    return " ".join(
        f"{RegulatoryStatus(status).name}[{first or ''}..{last or ''}]"
        for _id, status, first, last in rows
    )


async def follow(session, connection, world: World, shape: Shape) -> list[str]:
    """The shape with the answer at every place. Its faults."""
    faults: list[str] = []
    firsts: dict[bool, Seen | None] = {}  # with the answer before a sending, and after
    how, sending = shape.sending or ("", D.max.toordinal())
    _crm, events = shape.played()
    for at in range(shape.earliest, len(events) + 1):
        await session.commit()
        savepoint = await connection.begin_nested()
        try:
            await play(world, shape, at)
            found = await seen(world, shape, at, faults)
        except Exception as exc:  # what a manager, or the worker, would meet
            faults.append(f"answer after {at}: {type(exc).__name__}: {str(exc)[:200]}")
            found = None
        await session.rollback()
        await savepoint.rollback()
        session.expire_all()
        first = firsts.setdefault(at <= sending, found)
        if first is not None and found is not None and found.lines != first.lines:
            faults.append(f"answer after {at}: told {found.lines}, first {first.lines}")
        if how != "force":  # what is in force before the answer took effect before it
            first = next(iter(firsts.values()))
        if first is not None and found is not None and found.rows != first.rows:
            faults.append(f"answer after {at}: rows {found.rows}, first {first.rows}")
    return faults


def _log(shape: Shape, faults: list[str]) -> None:
    if os.environ.get("MATRIX_LOG"):
        with open(os.environ["MATRIX_LOG"], "a", encoding="utf-8") as log:
            log.write(f"{shape.name}\t{' | '.join(faults) or 'ok'}\n")


# -- the space ----------------------------------------------------------------------


def test_the_space_and_the_world_share_their_day():
    assert NOW.date() == TODAY


def test_the_crm_shows_the_row_that_covers_the_day():
    """``_there`` reads the core as crm-backend does: the row whose days cover
    today comes first."""
    assert rank(_ENDED, SINCE, GONE, SINCE) == 0


@pytest.mark.parametrize(
    ("found", "request_", "late", "shapes"),
    [pytest.param(*batch, id=name) for name, batch in space.batches()],
)
async def test_what_the_answer_finds(db_session, tmp_path, found, request_, late, shapes):
    world = await photographed(db_session, tmp_path, found, request=request_, late=late)
    await db_session.commit()
    connection = await db_session.connection()
    failed = {}
    for shape in shapes:
        faults = await follow(db_session, connection, world, shape)
        _log(shape, faults)
        if faults:
            failed[shape.name] = faults
    assert failed == {}
