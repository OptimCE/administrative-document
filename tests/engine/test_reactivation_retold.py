"""The module off, the CRM changes a step the annexe had planned; the module on
again (``engine.reconcile``). What the GRD is to be told comes out as if the
module had stayed on: the step taken back on its day, then on its new day,
and nothing is asked of the meter.

The cases are those of the record of 26/12/2026 (a meter in force, its exit
planned on 12/11, in a draft or sent; kept, deleted or moved to 22/11 while the
module is off; then the CRM says nothing more, another exit, a correction, a
take-back), widened to an exit deferred, moved earlier, of a meter the CRM
erased, a module back after the exit's day, an entry planned for a later day, a
key approved for a later day, a first photo nobody answered, an exit in force.

What each comes to is written below from the rules (``_exit_lines`` and the
others), not read from the engine: the lines a draft holds or the GRD was sent,
``(where, in or out, day)``."""

from __future__ import annotations

import datetime
import itertools
from typing import Any

import pytest
from sqlalchemy import select, text

from engine.routing import route_event
from engine.steps import steps_of
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.engine import test_corrections as c
from tests.engine.world import World, add_key, baseline_family, event, make_world

HOUR = datetime.timedelta(hours=1)
D, ONE, E0, E1 = c.DAY, c.ONE, c.EAN[0], c.EAN[1]
OUT, MOVED, EARLIER, NEXT = (D + n * ONE for n in (10, 20, 5, 40))  # 12/11, 22/11, 07/11, 12/12
IN, IN_MOVED, IN_EARLIER, IN_NEXT = (
    D + n * ONE for n in (30, 40, 20, 50)
)  # 02/12, 12/12, 22/11, 22/12
OFF = c.NOW + HOUR
SOON, LATE = c.NOW + 2 * HOUR, c.NOW + 18 * ONE  # back on 02/11, or on 20/11
_HELD = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED), int(ChangeStatus.APPLIED))


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


# -- the world ------------------------------------------------------------------------


async def _at(w: World, e, now: datetime.datetime):
    return await route_event(
        e,
        local=w.session,
        crm=SqlEngineCrmRead(w.session),
        registry=w.registry,
        region_of=lambda _code: 1,
        now=now,
    )


async def _filed(w: World, e, now: datetime.datetime) -> DossierModel:
    result = await _at(w, e, now)
    assert result.outcome.name == "ROUTED", result
    await c._sync(w, *result.dossiers)
    found = await w.session.get(DossierModel, result.dossiers[0])
    assert found is not None
    return found


async def _ends(w: World, day: datetime.date | None) -> None:
    """The CRM's record of the meter: in until the day before ``day``."""
    await w.session.execute(
        text("UPDATE meter_data SET end_date = :d WHERE ean = :e"),
        {"d": day and day - ONE, "e": E0},
    )


async def _starts(w: World, day: datetime.date) -> None:
    await w.session.execute(
        text("UPDATE meter_data SET start_date = :d WHERE ean = :e"), {"d": day, "e": E0}
    )


async def _erase(w: World) -> None:
    await w.session.execute(text("DELETE FROM meter_data WHERE ean = :e"), {"e": E0})


async def _off(w: World, *, ean: str = E1) -> None:
    """The module off, and seen so: an event comes meanwhile, filed nowhere."""
    await c.set_subscription(w, active=False, at=OFF)
    await _at(w, c._exit(w, D, ean=ean, at=OFF), OFF + HOUR)


async def _off_and_on(w: World, change_in_crm, back: datetime.datetime, *, ean: str = E1) -> list:
    """Off; the CRM changes; on again at ``back``; a first event takes the photo;
    every question answered by default. Returns what was asked of E0."""
    await _off(w, ean=ean)
    await change_in_crm()
    await c.set_subscription(w, active=True, at=back)
    await _filed(w, c._entry(w, back.date(), ean=ean, at=back + HOUR), back + 2 * HOUR)
    photo = await w.session.scalar(
        text("SELECT baseline_json FROM module_activation ORDER BY id DESC LIMIT 1")
    )
    asked = [[i["change"], i["default"]] for i in photo["items"] if i.get("subject_ref") == E0]
    await _service(w, back + 3 * HOUR).confirm_baseline(w.id_community, [], actor="admin")
    return asked


def _service(w: World, now: datetime.datetime):
    """The baseline's service, on the test's clock: what it proposes goes by the day."""
    from api.admin.service import AdminService
    from ports.core_effects_sqlalchemy import SqlCoreEffects

    class _OnTheDay(AdminService):
        def _now(self) -> datetime.datetime:
            return now

    return _OnTheDay(
        local_session=w.session,
        crm_session=w.session,
        crm_read=SqlEngineCrmRead(w.session),
        effects=SqlCoreEffects(w.session),
        registry=w.registry,
        region_of=lambda _code: 1,
    )


async def _told(w: World, events, now: datetime.datetime) -> None:
    for e in c._flagged(events) if events else ():
        await _at(w, e, now)
    for (d,) in (await w.session.execute(text("SELECT id FROM dossier ORDER BY id"))).tuples():
        await c._sync(w, d)


async def _lines(w: World) -> list[tuple[str, str, str]]:
    """What the drafts hold and the GRD was sent of E0 (the photo's own record
    left out)."""
    out = []
    for s in await steps_of(w.session, w.id_community, w.operation, E0):
        if not s.change.id_dossier or s.change.status not in _HELD:
            continue
        held = await w.session.get(DossierModel, s.change.id_dossier)
        assert held is not None
        if s.change.status == int(ChangeStatus.APPLIED):
            if held.family == baseline_family(w):
                continue
            where = "in_force"
        elif s.change.status == int(ChangeStatus.DEFERRED):
            where = "deferred"
        else:
            where = "sent" if held.status == 2 else "draft"
        out.append((where, "in" if s.enters else "out", str(s.payload.get("effective_date"))))
    return sorted(out)


def _line(where: str, way: str, day: datetime.date | None) -> list[tuple[str, str, str]]:
    return [(where, way, day.isoformat())] if day else []


# -- what each comes to ----------------------------------------------------------------


class _Plan:
    """The rules, on one meter's planned step: ``sent`` the one the GRD has,
    ``back`` its take-back filed, ``wait`` the step still to tell (its day and
    where it waits)."""

    def __init__(self, held: str, day: datetime.date, way: str) -> None:
        self.way = way
        self.first = day
        self.sent = held == "sent"
        self.back = False
        self.where = "deferred" if held == "deferred" else "draft"
        self.wait: datetime.date | None = None if self.sent else day

    def planned(self) -> datetime.date | None:
        if self.wait is not None:
            return self.wait
        return self.first if self.sent and not self.back else None

    def move(self, day: datetime.date | None) -> None:
        """The CRM has the planned step on ``day`` (None: no more)."""
        if self.wait is not None:
            self.wait = day
        elif self.sent and not self.back:
            self.back = True
            self.wait, self.where = day, "draft"

    def lines(self) -> list[tuple[str, str, str]]:
        inverse = {"in": "out", "out": "in"}[self.way]
        found = _line("sent", self.way, self.first if self.sent else None)
        found += _line("draft", inverse, self.first if self.back else None)
        found += _line(self.where, self.way, self.wait)
        return sorted(found)


def _crm_exit(now: str, back: datetime.date) -> datetime.date | None:
    erased = min(OUT, back)  # its day of deletion is lost: the photo's at the latest
    return {"kept": OUT, "deleted": None, "moved": MOVED, "earlier": EARLIER}.get(now, erased)


def _exit_lines(held: str, now: str, when: str, then: str) -> list[tuple[str, str, str]]:
    back = (SOON if when == "soon" else LATE).date()
    plan = _Plan(held, OUT, "out")
    crm = OUT if now == "uncut" else _crm_exit(now, back)
    if crm != OUT:
        plan.move(crm)  # told when the module comes back
    if then == "next":  # another exit, said on its own: the planned one was moved
        if plan.planned() is not None:
            plan.move(NEXT)
        else:
            plan.wait, plan.where = NEXT, "draft"
    elif then == "corrected" and crm is not None:
        plan.move(NEXT)
    elif then == "taken" and crm is not None:
        plan.move(None)
    return plan.lines()


def _entry_lines(held: str, now: str, then: str) -> list[tuple[str, str, str]]:
    plan = _Plan(held, IN, "in")
    crm = {"kept": IN, "deleted": None, "moved": IN_MOVED, "earlier": IN_EARLIER, "uncut": IN}[now]
    if crm != IN:
        plan.move(crm)
    if then == "corrected" and crm is not None:
        plan.move(IN_NEXT)
    elif then == "taken" and crm is not None:
        plan.move(None)
    return plan.lines()


# -- an exit planned -------------------------------------------------------------------

_CRM_DOES = ["kept", "deleted", "moved", "earlier", "erased"]
EXITS = [
    x
    for x in itertools.product(
        ["draft", "sent", "deferred"],
        _CRM_DOES,
        ["soon"],
        ["nothing", "next", "corrected", "taken"],
    )
    if x[1] != "erased" or x[3] == "nothing"
]
EXITS += list(itertools.product(["draft", "sent", "deferred"], _CRM_DOES, ["late"], ["nothing"]))
EXITS += list(
    itertools.product(
        ["draft", "sent", "deferred"], ["uncut"], ["soon"], ["next", "corrected", "taken"]
    )
)


@pytest.mark.parametrize(("held", "now", "when", "then"), EXITS, ids=["-".join(x) for x in EXITS])
async def test_an_exit_planned(world, held, now, when, then):
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    out = await c._filed(w, c._exit(w, OUT))
    if held == "sent":
        await c._send(w, out)
    if held == "deferred":
        await c._defer(w, out)
    back = SOON if when == "soon" else LATE
    crm = OUT if now == "uncut" else _crm_exit(now, back.date())
    asked: list[Any] = []
    if now != "uncut":

        async def change() -> None:
            await (_erase(w) if now == "erased" else _ends(w, crm))

        asked = await _off_and_on(w, change, back)
    at = back + 4 * HOUR
    if then == "next":
        await _ends(w, NEXT)
        events = [c._exit(w, NEXT, at=at)]
    elif then == "corrected" and crm is not None:
        await _ends(w, NEXT)
        events = [
            c._entry(w, crm, reason=c.TAKEN_BACK, correction="c", at=at),
            c._exit(w, NEXT, correction="c", at=at),
        ]
    elif then == "taken" and crm is not None:
        await _ends(w, None)
        events = [c._entry(w, crm, reason=c.TAKEN_BACK, correction="c", at=at)]
    else:
        events = []
    await _told(w, events, at + HOUR)

    assert asked == []  # the annexe knows what the GRD was told of it
    assert await _lines(w) == _exit_lines(held, now, when, then)


# -- an entry planned for a later day --------------------------------------------------

ENTRIES = list(
    itertools.product(
        ["draft", "sent", "deferred"],
        ["kept", "deleted", "moved", "earlier"],
        ["nothing", "corrected", "taken"],
    )
)
ENTRIES += list(itertools.product(["draft", "sent", "deferred"], ["uncut"], ["corrected", "taken"]))


@pytest.mark.parametrize(("held", "now", "then"), ENTRIES, ids=["-".join(x) for x in ENTRIES])
async def test_an_entry_planned(world, held, now, then):
    w = world
    await c.confirm(w)
    await c.add_meter(w, E0, start=IN)
    entry = await c._filed(w, c._entry(w, IN))
    if held == "sent":
        await c._send(w, entry)
    if held == "deferred":
        await c._defer(w, entry)
    crm = {"kept": IN, "deleted": None, "moved": IN_MOVED, "earlier": IN_EARLIER, "uncut": IN}[now]
    asked: list[Any] = []
    if now != "uncut":

        async def change() -> None:
            await (_erase(w) if crm is None else _starts(w, crm))

        asked = await _off_and_on(w, change, SOON)
    at = SOON + 4 * HOUR
    events = []
    if then == "corrected" and crm is not None:
        await _starts(w, IN_NEXT)
        events = [
            c._exit(w, crm, reason=c.TAKEN_BACK, correction="c", at=at),
            c._entry(w, IN_NEXT, correction="c", at=at),
        ]
    elif then == "taken" and crm is not None:
        await _erase(w)
        events = [c._exit(w, crm, reason=c.TAKEN_BACK, correction="c", at=at)]
    await _told(w, events, at + HOUR)

    assert asked == []
    assert await _lines(w) == _entry_lines(held, now, then)


# -- a key approved for a later day ----------------------------------------------------

KEYS = {
    # (held, what the CRM does while off): the lines of the keys, the one in force left out
    ("draft", "kept"): [("draft", "K1", IN)],
    ("draft", "replaced"): [("draft", "K2", IN)],
    ("draft", "followed"): [("draft", "K1", IN), ("draft", "K2", IN_MOVED)],
    ("draft", "approved_while_off"): [("draft", "K1", IN)],
    ("sent", "kept"): [("sent", "K1", IN)],
    ("sent", "replaced"): [("draft", "K2", IN), ("sent", "K1", IN)],
    ("sent", "followed"): [("draft", "K2", IN_MOVED), ("sent", "K1", IN)],
}


async def _approve(w: World, name: str, start: datetime.date, *, closing: int) -> int:
    """As crm-backend approves a key: the key in force before it closes the day before."""
    key = await add_key(w, name, start=start)
    await w.session.execute(
        text("UPDATE sharing_operation_key SET end_date = :d WHERE id_key = :k"),
        {"d": start - ONE, "k": closing},
    )
    return key


async def _key_lines(w: World, names: dict[int, str]) -> list[tuple[str, str, datetime.date]]:
    rows = await w.session.execute(
        select(ChangeModel, DossierModel.status)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(ChangeModel.id_community == w.id_community, ChangeModel.kind == "key_changed")
    )
    out = []
    for change, holder in rows.tuples():
        if change.status not in _HELD or change.status == int(ChangeStatus.APPLIED):
            continue
        where = "sent" if holder == 2 else "draft"
        if change.status == int(ChangeStatus.DEFERRED):
            where = "deferred"
        payload = change.payload_json or {}
        day = str(payload.get("start_date") or payload.get("effective_date"))
        out.append((where, names[int(change.subject_ref)], datetime.date.fromisoformat(day[:10])))
    return sorted(out)


@pytest.mark.parametrize(("held", "now"), list(KEYS), ids=["-".join(k) for k in KEYS])
async def test_a_key_planned(world, held, now):
    w = world
    names = {await add_key(w, "K0"): "K0"}
    await c.add_meter(w, E0)
    await c.confirm(w)
    k0 = next(iter(names))
    if now != "approved_while_off":
        k1 = await _approve(w, "K1", IN, closing=k0)
        names[k1] = "K1"
        payload = {
            "id_sharing_operation": w.operation,
            "id_key": k1,
            "key_name": "K1",
            "start_date": IN.isoformat(),
        }
        draft = await _filed(w, event(w, "operation.key_assigned", payload=payload), c.NOW + HOUR)
        if held == "sent":
            await c._send(w, draft)

    async def change() -> None:
        if now == "approved_while_off":
            names[await _approve(w, "K1", IN, closing=k0)] = "K1"
        elif now in ("replaced", "followed"):
            k1 = next(k for k, n in names.items() if n == "K1")
            names[await _approve(w, "K2", IN if now == "replaced" else IN_MOVED, closing=k1)] = "K2"

    await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    assert await _key_lines(w, names) == sorted(KEYS[(held, now)])


# -- a first photo nobody answered -----------------------------------------------------

UNANSWERED = list(itertools.product(["draft", "sent"], ["kept", "deleted", "moved"]))


@pytest.mark.parametrize(("held", "now"), UNANSWERED, ids=["-".join(x) for x in UNANSWERED])
async def test_a_first_photo_nobody_answered(world, held, now):
    w = world
    await c.add_meter(w, E0)
    await _filed(w, c._entry(w, D, ean=c.EAN[2], at=c.NOW - HOUR), c.NOW)  # the photo asks
    await _ends(w, OUT)
    out = await _filed(w, c._exit(w, OUT), c.NOW + HOUR)
    if held == "sent":
        await c._send(w, out)
    crm = {"kept": OUT, "deleted": None, "moved": MOVED}[now]

    async def change() -> None:
        await _ends(w, crm)

    asked = await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    plan = _Plan(held, OUT, "out")
    if crm != OUT:
        plan.move(crm)
    assert asked == [["present", "active"]]  # that question is still the manager's
    assert await _lines(w) == plan.lines()


# -- an exit in force ------------------------------------------------------------------


@pytest.mark.parametrize("now", ["kept", "deleted"])
async def test_an_exit_in_force(world, now):
    """The GRD took the meter out; the CRM says it never left: its exit is taken
    back on its day, as when the module is on."""
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    out = await c._filed(w, c._exit(w, OUT))
    await c._in_force(w, out, on=await c._to_signed(w, out))

    async def change() -> None:
        await _ends(w, OUT if now == "kept" else None)

    asked = await _off_and_on(w, change, LATE)
    await _told(w, [], LATE + 5 * HOUR)

    back = [] if now == "kept" else [("draft", "in", OUT.isoformat())]
    assert asked == []
    assert await _lines(w) == sorted([("in_force", "out", OUT.isoformat()), *back])


# -- the badges, at once ---------------------------------------------------------------


async def _a_draft_exit_deleted_while_off(w: World) -> DossierModel:
    """A meter in force, its exit in a draft; the module off, the CRM deletes
    that exit; the module on again."""
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    draft = await c._filed(w, c._exit(w, OUT))
    await _off(w)
    await _ends(w, None)
    await c.set_subscription(w, active=True, at=SOON)
    return draft


async def _badge(w: World) -> int:
    rows = [r for r in await c._rows(w) if r["subject_ref"] == E0]
    return int(rows[-1]["regulatory_status"])


async def test_the_first_event_says_which_badges_to_bring_in_line(world):
    w = world
    draft = await _a_draft_exit_deleted_while_off(w)

    result = await _at(w, c._entry(w, SOON.date(), ean=E1, at=SOON + HOUR), SOON + 2 * HOUR)
    await c._sync(w, *result.to_sync)

    assert draft.id in result.to_sync
    assert await _badge(w) == int(c.ACTIVE)


def _clock(monkeypatch, cls) -> None:
    monkeypatch.setattr(cls, "_now", lambda *_a: SOON + 2 * HOUR)


async def test_the_dashboard_brings_them_in_line_too(world, monkeypatch):
    from api.admin.service import AdminService
    from ports.core_effects_sqlalchemy import SqlCoreEffects

    w = world
    await _a_draft_exit_deleted_while_off(w)
    _clock(monkeypatch, AdminService)
    service = AdminService(
        local_session=w.session,
        crm_session=w.session,
        crm_read=SqlEngineCrmRead(w.session),
        effects=SqlCoreEffects(w.session),
        registry=w.registry,
        region_of=lambda _code: 1,
    )

    await service.baseline(w.id_community)

    assert await _badge(w) == int(c.ACTIVE)


async def test_so_does_the_module_s_status(world, monkeypatch):
    from api.admin.procedures import ProcedureService
    from ports.core_effects_sqlalchemy import SqlCoreEffects

    w = world
    await _a_draft_exit_deleted_while_off(w)
    _clock(monkeypatch, ProcedureService)
    service = ProcedureService(
        local_session=w.session,
        crm_session=w.session,
        crm_read=SqlEngineCrmRead(w.session),
        effects=SqlCoreEffects(w.session),
        registry=w.registry,
        region_of=lambda _code: 1,
    )

    await service.status(w.id_community)

    assert await _badge(w) == int(c.ACTIVE)


# -- what is left as it is -------------------------------------------------------------


async def test_the_end_of_an_operation_is_not_taken_back(db_session, tmp_path):
    """Its exits are the annexe's own, without a day: nothing to read against
    the CRM, which closed the meters' records with the operation."""
    from tests.engine import test_end_of_operation as end

    w, _key = await end._running_operation(db_session, tmp_path)
    await end._ended(w)
    before = await _lines(w)

    async def change() -> None:
        await w.session.execute(
            text("UPDATE meter_data SET end_date = :d WHERE id_community = :c"),
            {"d": end.LAST_DAY, "c": w.id_community},
        )

    back = datetime.datetime.combine(end.EFFECT + 5 * ONE, datetime.time(9), datetime.UTC)
    await _off_and_on(w, change, back, ean=c.EAN[5])
    await _told(w, [], back + 5 * HOUR)

    assert [(where, way) for where, way, _day in before] == [("in_force", "out")]
    assert await _lines(w) == before


async def test_an_entry_whose_stay_the_crm_merged_with_the_one_before(world):
    """The exit before it sent, then both deleted: which step the CRM undid is
    not plain from its records, and the annexe leaves them as they are."""
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    await c._send(w, await c._filed(w, c._exit(w, OUT)))
    await c.add_meter(w, E0, start=IN)
    await c._filed(w, c._entry(w, IN))

    async def change() -> None:
        await w.session.execute(
            text("DELETE FROM meter_data WHERE ean = :e AND start_date = :d"), {"e": E0, "d": IN}
        )
        await _ends(w, None)

    await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    assert await _lines(w) == [("draft", "in", IN.isoformat()), ("sent", "out", OUT.isoformat())]


async def test_an_exit_whose_records_begin_after_it(world):
    """The CRM moved the meter's entry past its exit: no stay of the CRM is
    the one the exit ends."""
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    await c._filed(w, c._exit(w, OUT))

    async def change() -> None:
        await _starts(w, NEXT)
        await _ends(w, None)

    await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    assert await _lines(w) == [("draft", "out", OUT.isoformat())]


async def test_records_that_follow_each_other_are_one_stay(world):
    w = world
    await c.add_meter(w, E0, start=datetime.date(2025, 6, 1), end=datetime.date(2026, 10, 31))
    await c.add_meter(w, E0, start=datetime.date(2026, 11, 1), end=OUT - ONE)
    await c.add_meter(w, E0, start=IN)

    stays = await SqlEngineCrmRead(w.session).stays(w.id_community, w.operation, E0)

    assert stays == [(datetime.date(2025, 6, 1), OUT - ONE), (IN, None)]


async def test_an_exit_said_twice_on_its_day_is_filed_once(world):
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    await c._filed(w, c._exit(w, OUT))

    again = await _at(w, c._exit(w, OUT), c.NOW + 5 * HOUR)

    assert again.outcome.name == "ALREADY_REFLECTED"
    assert await _lines(w) == [("draft", "out", OUT.isoformat())]


async def test_an_exit_is_not_moved_over_a_comeback(world):
    """In on 22/11, out on 12/11 filed after it, then out on 12/12: the comeback
    stands between the two exits, the first one is not moved, and the last is a
    step of its own."""
    w = world
    await c._filed(w, c._entry(w, MOVED))
    await c._filed(w, c._exit(w, OUT))

    await _told(w, [c._exit(w, NEXT, at=c.NOW + 5 * HOUR)], c.NOW + 6 * HOUR)

    assert await _lines(w) == [
        ("draft", "in", MOVED.isoformat()),
        ("draft", "out", OUT.isoformat()),
        ("draft", "out", NEXT.isoformat()),
    ]


async def test_an_exit_in_force_is_not_moved_by_another_one(world):
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    out = await c._filed(w, c._exit(w, OUT))
    await c._in_force(w, out, on=await c._to_signed(w, out))

    again = await _at(w, c._exit(w, NEXT, at=c.NOW + 5 * HOUR), c.NOW + 6 * HOUR)

    assert again.outcome.name == "ALREADY_REFLECTED"
    assert await _lines(w) == [("in_force", "out", OUT.isoformat())]


async def test_so_does_the_answer_when_it_takes_the_photo(world, monkeypatch):
    from api.admin.service import AdminService
    from ports.core_effects_sqlalchemy import SqlCoreEffects

    w = world
    await _a_draft_exit_deleted_while_off(w)
    _clock(monkeypatch, AdminService)
    service = AdminService(
        local_session=w.session,
        crm_session=w.session,
        crm_read=SqlEngineCrmRead(w.session),
        effects=SqlCoreEffects(w.session),
        registry=w.registry,
        region_of=lambda _code: 1,
    )

    await service.confirm_baseline(w.id_community, [], actor="admin")

    assert await _badge(w) == int(c.ACTIVE)


async def test_an_exit_whose_stay_the_crm_no_longer_has(world):
    """Out, back, out again; the CRM deletes the second stay while the module is
    off: its records end before the annexe's last entry, and which step to undo
    is not plain. The annexe leaves them as they are."""
    w = world
    await c.add_meter(w, E0, end=OUT - ONE)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await c._send(w, await c._filed(w, c._exit(w, OUT)))
    await c.add_meter(w, E0, start=IN, end=IN_NEXT - ONE)
    await c._send(w, await c._filed(w, c._entry(w, IN)))
    await c._filed(w, c._exit(w, IN_NEXT))

    async def change() -> None:
        await w.session.execute(
            text("DELETE FROM meter_data WHERE ean = :e AND start_date = :d"), {"e": E0, "d": IN}
        )

    await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    assert await _lines(w) == [
        ("draft", "out", IN_NEXT.isoformat()),
        ("sent", "in", IN.isoformat()),
        ("sent", "out", OUT.isoformat()),
    ]


async def test_a_deferred_exit_moved_while_off_is_audited_as_carried(world):
    """As when the module is on: the deferral goes with the exit to its new day,
    and an audit line says so."""
    w = world
    await c.add_meter(w, E0)
    await c.confirm(w, c.ChoiceIn(c.item_key(1, w.operation, E0), c.Choice.ACTIVE))
    await _ends(w, OUT)
    await c._defer(w, await c._filed(w, c._exit(w, OUT)))

    async def change() -> None:
        await _ends(w, MOVED)

    await _off_and_on(w, change, SOON)

    (moved,) = [
        s.change
        for s in await steps_of(w.session, w.id_community, w.operation, E0)
        if s.change.status == int(ChangeStatus.DEFERRED)
    ]
    lines = await w.session.execute(
        text("SELECT action, payload_json FROM audit_outbox WHERE id_community = :c"),
        {"c": w.id_community},
    )
    assert [(a, p["change"]) for a, p in lines.tuples()] == [
        ("administrative_document.change.deferral_carried", moved.id)
    ]


async def test_an_entry_in_force_is_left_as_the_grd_has_it(world):
    """Only an exit, or an entry still to come, is read against the CRM: the
    day an entry went into force on is the one the GRD has."""
    w = world
    came = D - 30 * ONE
    await c.confirm(w)
    await c.add_meter(w, E0, start=came)
    entry = await c._filed(w, c._entry(w, came))
    await c._in_force(w, entry, on=await c._to_signed(w, entry))

    async def change() -> None:
        await _starts(w, came + 10 * ONE)

    asked = await _off_and_on(w, change, SOON)
    await _told(w, [], SOON + 5 * HOUR)

    assert asked == []
    assert await _lines(w) == [("in_force", "in", came.isoformat())]


@pytest.mark.parametrize(
    ("day", "retold"), [(OUT, True), (D - 5 * ONE, False)], ids=["to come", "gone by"]
)
async def test_a_first_photo_taken_again_proposes_what_the_grd_has(world, day, retold):
    """A first photo nobody answered, an exit sent since, deleted in the CRM while
    the module was off. One still to come is taken back with the photo: the GRD
    has the meter today, « active » is proposed, and nothing more is filed. One
    gone by is the question's (``baseline.as_proposed``): the GRD has the meter
    out today, « not notified » is proposed, its entry told; no take-back beside
    it, which would tell the GRD the meter came back twice."""
    w = world
    await c.add_meter(w, E0)
    await _filed(w, c._entry(w, D, ean=c.EAN[2], at=c.NOW - HOUR), c.NOW)  # the photo asks
    await _ends(w, day)
    await c._send(w, await _filed(w, c._exit(w, day), c.NOW + HOUR))
    await _off(w)
    await _ends(w, None)
    await c.set_subscription(w, active=True, at=SOON)
    await _filed(w, c._entry(w, D, ean=E1, at=SOON + HOUR), SOON + 2 * HOUR)

    view = await _service(w, SOON + 3 * HOUR).baseline(w.id_community)
    (proposed,) = [i["default_choice"] for i in view["items"] if i["subject_ref"] == E0]
    await _service(w, SOON + 3 * HOUR).confirm_baseline(w.id_community, [], actor="admin")

    sent = ("sent", "out", day.isoformat())
    if retold:
        assert proposed == c.Choice.ACTIVE
        assert await _lines(w) == [("draft", "in", day.isoformat()), sent]
    else:
        assert proposed == c.Choice.NOT_NOTIFIED
        assert await _lines(w) == [("draft", "in", "None"), sent]
