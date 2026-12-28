"""« Corriger et renvoyer » (``engine.refiling``, through ``ProcedureService``,
as the screen calls it: with no change named), on the fake regulator: what a
refused or lapsed procedure's changes become once the CRM has moved on."""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import text

from api.admin.procedures import ProcedureService
from core.errors.errors import ErrorException
from engine.baseline import Choice, ChoiceIn, item_key
from engine.lifecycle import bound_to
from engine.steps import correction_of, place_of
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus
from shared.custom_errors import errors
from shared.models.local_models import ChangeModel, DossierModel
from tests.engine.test_corrected_steps import MOVED, _drafts, _exclude
from tests.engine.test_corrections import _corrected, _on
from tests.engine.test_effects import _answer
from tests.engine.test_known_entry import confirm
from tests.engine.test_moves import (
    DAY,
    ONE,
    TAKEN_BACK,
    _active,
    _entry,
    _exit,
    _filed,
    _send,
    _step,
    _sync,
    _told,
)
from tests.engine.world import EAN, World, add_meter, changes, dossier, make_world, procedures

D1, D2, D3, D4 = (DAY + days * ONE for days in (60, 90, 120, 150))
#: Still to come for the clock the product reads, too.
FAR = datetime.date(2090, 1, 1)


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


async def _records(world: World, *stays: tuple[datetime.date, datetime.date | None]) -> None:
    """The CRM's records of the meter: (first day, first day out)."""
    await world.session.execute(text("DELETE FROM meter_data WHERE ean = :e"), {"e": EAN[0]})
    for first, out in stays:
        await add_meter(world, EAN[0], start=first, end=out - ONE if out else None, status=3)


async def _put_down(world: World, procedure: DossierModel, how: str = "refused") -> None:
    await _send(world, procedure)
    if how == "refused":
        if (await dossier(world, procedure.id)).variant == "full":
            await _answer(world, procedure, "review_ack")
        await _answer(world, procedure, "refusal")
    else:
        await _step(world, procedure, "missing_info")
        await _step(world, procedure, "lapsed")
    await _sync(world, procedure.id)


async def _refile(world: World, procedure: DossierModel, *ids: int) -> dict:
    service = ProcedureService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )
    result: dict = await service.refile(
        world.id_community, procedure.id, change_ids=ids or None, actor="manager-1"
    )
    return result


async def _refused_to(world: World, procedure: DossierModel, *ids: int) -> int:
    with pytest.raises(ErrorException) as refused:
        await _refile(world, procedure, *ids)
    return int(refused.value.error.code)


async def _latest(world: World) -> DossierModel:
    return (await procedures(world))[-1]


def _in(day: datetime.date) -> tuple[str, str]:
    return "meter_added", day.isoformat()


def _out(day: datetime.date) -> tuple[str, str]:
    return "meter_removed", day.isoformat()


@pytest.mark.parametrize("how", ["refused", "lapsed"])
class TestAStepOnItsOwnDay:
    async def test_an_entry_to_come(self, world, how):
        await _records(world, (D1, None))
        entry = await _filed(world, _entry(world, D1))
        await _put_down(world, entry, how)

        await _refile(world, entry)

        assert await _drafts(world) == [[_in(D1)]]

    async def test_an_entry_and_its_exit_of_one_procedure(self, world, how):
        await _records(world, (D1, D2))
        both = await _filed(world, _entry(world, D1), _exit(world, D2))
        await _put_down(world, both, how)

        await _refile(world, both)

        assert await _drafts(world) == [[_in(D1), _out(D2)]]

    async def test_moved_since_it_is_not_filed_beside_its_new_day(self, world, how):
        """Whichever way it moved: the meter is in the operation today, or on
        the old day, all the same."""
        entry = await _filed(world, _entry(world, D2))
        await _put_down(world, entry, how)
        for correction, was, day in (("c1", D2, D3), ("c2", D3, D1)):
            await _records(world, (day, None))
            await _told(
                world, *_corrected(world, correction, ("out", was, TAKEN_BACK), ("in", day, MOVED))
            )

            assert await _refused_to(world, entry) == errors.admin.NOT_REFILABLE.code
            assert (await _drafts(world))[-1] == [_in(day)]

    async def test_beside_a_live_entry_it_does_not_fit(self, world, how):
        """In, out (skipped: the entry was never told), in again, in a draft:
        the first entry alone would have the meter in twice."""
        entry = await _filed(world, _entry(world, D1))
        await _put_down(world, entry, how)
        await _records(world, (D1, D2), (D3, None))
        await _told(world, _exit(world, D2), _entry(world, D3))
        assert (await _drafts(world))[-1] == [_in(D3)]

        assert await _refused_to(world, entry) == errors.admin.NOT_REFILABLE.code


@pytest.mark.parametrize("how", ["refused", "lapsed"])
@pytest.mark.parametrize("to", [D2 + 10 * ONE, D2 - 10 * ONE], ids=["later", "earlier"])
class TestACorrectiveWhole:
    """The step the GRD has, taken back, and its new day: refiled together."""

    async def _corrective(self, world: World, kind: str, to: datetime.date, how: str):
        if kind == "in":
            await _send(world, await _filed(world, _entry(world, D2)))
            events = ("out", D2, TAKEN_BACK), ("in", to, MOVED)
            await _records(world, (to, None))
        else:
            await _active(world)
            await _send(world, await _filed(world, _exit(world, D2)))
            events = ("in", D2, TAKEN_BACK), ("out", to, MOVED)
            await _records(world, (DAY, to))
        await _told(world, *_corrected(world, "c1", *events))
        corrective = await _latest(world)
        await _put_down(world, corrective, how)
        return corrective

    @pytest.mark.parametrize("named", [None, 0, 1], ids=["all", "take-back", "new day"])
    @pytest.mark.parametrize("kind", ["in", "out"])
    async def test_refiled(self, world, kind, named, to, how):
        corrective = await self._corrective(world, kind, to, how)
        halves = await changes(world, corrective.id)

        result = await _refile(world, corrective, *([] if named is None else [halves[named].id]))

        back, moved = (_out(D2), _in(to)) if kind == "in" else (_in(D2), _out(to))
        assert (await _drafts(world))[-1] == [back, moved]
        one, two = await changes(world, (await _latest(world)).id)
        assert result["changes"] == [one.id, two.id]
        assert await bound_to(world.session, one) == [two]
        assert one.payload_json["takes_back"] == halves[0].payload_json["takes_back"]

    @pytest.mark.parametrize("kind", ["in", "out"])
    async def test_moved_again_it_is_the_new_corrective_s(self, world, kind, to, how):
        corrective = await self._corrective(world, kind, to, how)
        last = D2 + 25 * ONE
        await _records(world, (last, None) if kind == "in" else (DAY, last))
        back = "out" if kind == "in" else "in"
        await _told(world, *_corrected(world, "c2", (back, to, TAKEN_BACK), (kind, last, MOVED)))
        held = await _drafts(world)

        assert await _refused_to(world, corrective) == errors.admin.NOT_REFILABLE.code
        assert await _drafts(world) == held

    async def test_refiled_then_moved_again(self, world, to, how):
        """Its new row says where the step stands, not the refused one."""
        corrective = await self._corrective(world, "in", to, how)
        await _refile(world, corrective)
        last = D2 + 25 * ONE

        await _told(world, *_corrected(world, "c2", ("out", to, TAKEN_BACK), ("in", last, MOVED)))

        assert (await _drafts(world))[-1] == [_out(D2), _in(last)]


class TestADeletionRefiled:
    async def test_the_two_steps_of_a_deleted_record(self, world):
        await _active(world)
        for core_event in (_exit(world, D1), _entry(world, D2)):
            await _send(world, await _filed(world, core_event))
        await _records(world, (DAY, None))
        await _told(world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", D1, TAKEN_BACK)))
        corrective = await _latest(world)
        await _put_down(world, corrective)

        await _refile(world, corrective)

        assert (await _drafts(world))[-1] == [_out(D2), _in(D1)]
        one, two = await changes(world, (await _latest(world)).id)
        # Still one correction, whichever of the two is deferred or excluded.
        assert await bound_to(world.session, one) == [two]
        assert await bound_to(world.session, two) == [one]


class TestAStepRefusedWithItsCorrective:
    """The corrective refused, and the step it corrected too: the GRD has
    neither, there is nothing to take back."""

    @pytest.mark.parametrize("to", [D2 + 10 * ONE, D2 - 10 * ONE], ids=["later", "earlier"])
    @pytest.mark.parametrize("first", ["corrective", "entry"])
    async def test_the_new_day_goes_alone(self, world, first, to):
        entry = await _filed(world, _entry(world, D2))
        await _send(world, entry)
        await _records(world, (to, None))
        await _told(world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", to, MOVED)))
        corrective = await _latest(world)
        await _put_down(world, corrective)
        await _answer(world, entry, "review_ack")
        await _answer(world, entry, "refusal")
        await _sync(world, entry.id)
        assert await _drafts(world) == []

        if first == "entry":  # not on the day the CRM has it no more
            assert await _refused_to(world, entry) == errors.admin.NOT_REFILABLE.code
        result = await _refile(world, corrective)

        assert await _drafts(world) == [[_in(to)]]
        assert len(result["changes"]) == 1
        assert await _refused_to(world, entry) == errors.admin.NOT_REFILABLE.code

    @pytest.mark.parametrize("last", ["first corrective", "second corrective"])
    async def test_two_correctives_refused_after_a_step_the_grd_has(self, world, last):
        """The GRD has the first day: it is taken back, once, whichever answer
        came last."""
        await _send(world, await _filed(world, _entry(world, D1)))
        correctives = []
        for correction, was, day in (("c1", D1, D2), ("c2", D2, D3)):
            await _records(world, (day, None))
            await _told(
                world, *_corrected(world, correction, ("out", was, TAKEN_BACK), ("in", day, MOVED))
            )
            correctives.append(await _latest(world))
            await _send(world, correctives[-1])
        one, two = correctives
        for corrective in (two, one) if last == "first corrective" else (one, two):
            if (await dossier(world, corrective.id)).variant == "full":
                await _answer(world, corrective, "review_ack")
            await _answer(world, corrective, "refusal")
            await _sync(world, corrective.id)

        if last == "first corrective":
            assert await _refused_to(world, two) == errors.admin.NOT_REFILABLE.code
            await _refile(world, one)
        assert await _drafts(world) == [[_out(D1)]]  # else, by the engine itself
        await _refile(world, two)

        assert await _drafts(world) == [[_out(D1), _in(D3)]]


class TestACorrectiveThatTellsNothing:
    """The entry refused, its exit sent in a procedure of its own: the GRD has
    the exit of a meter that never came. The corrective of that exit, refused
    too, would have it add a meter nobody wants there (``engine.tidying``
    excludes it from a draft)."""

    async def _refused(self, world: World, last: str, *steps: tuple) -> list[DossierModel]:
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        await _send(world, await _filed(world, _exit(world, D2)))
        await _told(world, *_corrected(world, "c", *steps))
        corrective = await _latest(world)
        await _send(world, corrective)
        both = [entry, corrective]
        for procedure in both if last == "corrective" else reversed(both):
            await _put_down_sent(world, procedure)
        assert await _drafts(world) == []
        return both

    @pytest.mark.parametrize("last", ["corrective", "entry"])
    async def test_of_a_deleted_record(self, world, last):
        _entry_, corrective = await self._refused(
            world, last, ("in", D2, TAKEN_BACK), ("out", D1, TAKEN_BACK)
        )
        await _records(world)

        assert await _refused_to(world, corrective) == errors.admin.NOT_REFILABLE.code
        assert await _drafts(world) == []

    @pytest.mark.parametrize("last", ["corrective", "entry"])
    async def test_of_an_exit_moved_until_its_entry_is_filed_again(self, world, last):
        entry, corrective = await self._refused(
            world, last, ("in", D2, TAKEN_BACK), ("out", D3, MOVED)
        )
        await _records(world, (D1, D3))

        assert await _refused_to(world, corrective) == errors.admin.NOT_REFILABLE.code
        await _refile(world, entry)
        await _refile(world, corrective)

        assert await _drafts(world) == [[_in(D1), _in(D2), _out(D3)]]

    async def test_an_exit_waits_for_its_entry(self, world):
        procedures_ = []
        for core_event in (_entry(world, D1), _exit(world, D2)):
            procedures_.append(await _filed(world, core_event))
            await _send(world, procedures_[-1])
        for procedure in reversed(procedures_):
            await _put_down_sent(world, procedure)
        await _records(world, (D1, D2))
        entry, exit_ = procedures_

        assert await _refused_to(world, exit_) == errors.admin.NOT_REFILABLE.code
        await _refile(world, entry)
        await _refile(world, exit_)

        assert await _drafts(world) == [[_in(D1), _out(D2)]]


class TestWhatIsKeptOfTheFirstFiling:
    async def test_it_is_no_event_of_the_correction_it_came_from(self, world):
        """Its place is where it is filed again, and the correction is over."""
        await _active(world)
        for core_event in (_exit(world, D2), _entry(world, D4)):
            await _send(world, await _filed(world, core_event))
        await _records(world, (DAY, D1), (D4, None))
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D4, TAKEN_BACK),
                ("in", D2, TAKEN_BACK),
                ("out", D1, MOVED),
                ("in", D4, MOVED),
            ),
        )
        comeback = next(c for c in await changes(world) if _on(c) == D4 and c.source_event_id)
        held = await dossier(world, comeback.id_dossier or 0)
        assert comeback.payload_json["announced_again"] > comeback.id
        corrective = await _latest(world)
        await _put_down(world, corrective)
        await _put_down_sent(world, held)

        await _refile(world, corrective)
        await _refile(world, held)

        filed = [c for c in await changes(world) if "refiled_from" in c.payload_json]
        assert {_step_of(c) for c in filed} == {_in(D2), _out(D1), _in(D4)}
        for change in filed:
            assert place_of(change) == change.id
            assert correction_of(change.payload_json) is None
            assert "correction_last" not in change.payload_json


class TestAMeterWhoseEntryHasNoDay:
    async def test_a_comeback_waits_for_its_exit(self, world):
        """Known since before the module, its exit and its comeback refused:
        the comeback alone would have the GRD add a meter it has."""
        await add_meter(world, EAN[0])
        await confirm(world, ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.ACTIVE))
        await _records(world, (DAY - 90 * ONE, D1), (D2, None))
        exit_ = await _filed(world, _exit(world, D1))
        await _send(world, exit_)
        comeback = await _filed(world, _entry(world, D2))
        await _send(world, comeback)
        for procedure in (exit_, comeback):
            await _put_down_sent(world, procedure)

        assert await _refused_to(world, comeback) == errors.admin.NOT_REFILABLE.code
        await _refile(world, exit_)
        await _refile(world, comeback)

        assert await _drafts(world) == [[_out(D1), _in(D2)]]

    async def test_refused_it_is_refiled_with_its_exit(self, world):
        await add_meter(world, EAN[0], end=FAR - ONE)
        key = item_key(1, world.operation, EAN[0])
        await confirm(world, ChoiceIn(key, Choice.NOT_NOTIFIED))
        (entry,) = [c for c in await changes(world) if c.kind == "meter_added"]
        procedure = await dossier(world, entry.id_dossier or 0)
        await _send(world, procedure)
        await _filed(world, _exit(world, FAR))
        await _put_down_sent(world, procedure)
        assert await _drafts(world) == []

        await _refile(world, procedure)

        assert await _drafts(world) == [[("meter_added", None), _out(FAR)]]


async def _put_down_sent(world: World, procedure: DossierModel) -> None:
    """Refused, or lapsed where the GRD only takes note."""
    if (await dossier(world, procedure.id)).variant == "full":
        await _answer(world, procedure, "review_ack")
        await _answer(world, procedure, "refusal")
    else:
        await _step(world, procedure, "missing_info")
        await _step(world, procedure, "lapsed")
    await _sync(world, procedure.id)


class TestWhatTheGrdWasNotTold:
    """The steps after a refused one say nothing without it: they come along."""

    async def test_the_exit_excluded_with_the_refusal(self, world):
        await _records(world, (D1, D3))
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        await _filed(world, _exit(world, D3))
        (left,) = await changes(world, (await _latest(world)).id)
        await _answer(world, entry, "review_ack")
        await _answer(world, entry, "refusal")
        assert (left.status, await _drafts(world)) == (ChangeStatus.EXCLUDED, [])

        await _refile(world, entry)

        assert await _drafts(world) == [[_in(D1), _out(D3)]]
        exit_ = (await changes(world, (await _latest(world)).id))[-1]
        assert exit_.payload_json["refiled_from"] == left.id
        assert left.payload_json["refiled"]["change"] == exit_.id

    async def test_the_exit_and_the_comeback_skipped(self, world):
        entry = await _filed(world, _entry(world, D1))
        await _put_down(world, entry)
        await _records(world, (D1, D2), (D3, None))
        await _told(world, _exit(world, D2))

        await _refile(world, entry)

        assert await _drafts(world) == [[_in(D1), _out(D2), _in(D3)]]

    async def test_a_comeback_after_a_lapsed_exit(self, world):
        await _active(world)
        out = await _filed(world, _exit(world, D1))
        await _put_down(world, out, "lapsed")
        await _records(world, (DAY, D1), (D2, None))

        await _refile(world, out)

        assert (await _drafts(world))[-1] == [_out(D1), _in(D2)]

    async def test_up_to_the_step_the_grd_has(self, world):
        """A corrected entry: the exit already filed is not filed again."""
        await _send(world, await _filed(world, _entry(world, D1)))
        await _records(world, (D2, D4))
        await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))
        corrective = await _latest(world)
        await _send(world, corrective)
        await _filed(world, _exit(world, D4))
        await _answer(world, corrective, "review_ack")
        await _answer(world, corrective, "refusal")
        await _sync(world, corrective.id)

        await _refile(world, corrective)

        (held,) = [d for d in await _drafts(world) if d]
        assert sorted(held) == sorted([_out(D4), _out(D1), _in(D2)])

    async def test_not_the_exit_a_manager_excluded(self, world):
        await _records(world, (D1, D3))
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        draft = await _filed(world, _exit(world, D3))
        await _exclude(world, draft, D3)
        await _answer(world, entry, "review_ack")
        await _answer(world, entry, "refusal")
        await _sync(world, entry.id)

        await _refile(world, entry)

        assert [_step_of(c) for c in await changes(world) if c.status == ChangeStatus.ATTACHED] == [
            _in(D1)
        ]


def _step_of(change: ChangeModel) -> tuple[str, str]:
    day = _on(change)
    assert day is not None
    return change.kind, day.isoformat()


class TestLeavingOn:
    """``EngineCrmRead.leaving_on``: the first day on or after ``since`` the
    CRM no longer has the meter in the operation."""

    async def test_a_meter_whose_records_follow_each_other(self, world):
        await _records(world, (D1, D2), (D2, D3), (D4, None))
        crm = SqlEngineCrmRead(world.session)

        async def out(since: datetime.date) -> datetime.date | None:
            found: datetime.date | None = await crm.leaving_on(
                world.id_community, world.operation, EAN[0], since=since
            )
            return found

        assert await out(D1) == D3
        assert await out(D2 + ONE) == D3
        assert await out(D3 + ONE) == D3 + ONE  # out already
        assert await out(D4) is None
        assert await crm.leaving_on(world.id_community + 1, world.operation, EAN[0], since=D1) == D1
