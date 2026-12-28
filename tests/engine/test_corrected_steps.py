"""What the annexe files of a correction, and what goes together in the
corrective draft, on the fake regulator (the fourth review of the neighbouring
defects): a step the GRD never heard of, the two halves of a corrected step,
and a take-back whose original it does not hold on that day."""

from __future__ import annotations

import datetime

import pytest

from engine.events import CoreEvent
from engine.lifecycle import bound_to
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus
from shared.models.local_models import ChangeModel, DossierModel
from tests.engine.test_corrections import _corrected, _on
from tests.engine.test_effects import _answer
from tests.engine.test_moves import (
    DAY,
    ONE,
    TAKEN_BACK,
    _active,
    _defer,
    _entry,
    _exit,
    _filed,
    _send,
    _standing,
    _step,
    _sync,
    _told,
)
from tests.engine.world import World, changes, dossier, make_world, procedures

REFLECTED, ROUTED = EventOutcome.ALREADY_REFLECTED, EventOutcome.ROUTED
MOVED = "configuration"
D1, D2, D3 = DAY + 60 * ONE, DAY + 90 * ONE, DAY + 120 * ONE


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


async def _exclude(world: World, procedure: DossierModel, *days: datetime.date) -> None:
    """« Exclure » on the first of these steps, which takes the others along,
    each the answer of the one before it (``ProcedureService``)."""
    why: dict[str, object] = {"reason": "by hand"}
    for change in await changes(world, procedure.id):
        if _on(change) in days and change.status == int(ChangeStatus.ATTACHED):
            change.status = int(ChangeStatus.EXCLUDED)
            change.payload_json = {**change.payload_json, "excluded": why}
            why = {"reason": "answers_excluded", "answers": change.id}
    await world.session.flush()
    await _sync(world, procedure.id)


async def _drafts(world: World) -> list[list[tuple]]:
    """What each open draft holds: (kind, day[, "deferred"])."""
    return [
        held
        for _family, status, held in await _standing(world)
        if status in (ProcedureStatus.DRAFT, ProcedureStatus.READY)
    ]


def _step_of(change: ChangeModel) -> tuple[str, datetime.date | None]:
    return change.kind, _on(change)


# -- a step the GRD does not hold ---------------------------------------------------------


class TestAStepTheGrdNeverHeardOf:
    """Excluded by a manager, refused, or in a procedure that lapsed: taking
    it back tells the GRD nothing, its new day is a new step."""

    async def _dead(self, world: World, how: str) -> None:
        procedure = await _filed(world, _entry(world, D1))
        if how == "excluded":
            await _exclude(world, procedure, D1)
            await _step(world, procedure, "cancelled")  # emptied
            return
        await _send(world, procedure)
        if how == "refused":
            await _answer(world, procedure, "review_ack")
            await _answer(world, procedure, "refusal")
        else:
            await _step(world, procedure, "missing_info")
            await _step(world, procedure, "lapsed")
        await _sync(world, procedure.id)

    @pytest.mark.parametrize("how", ["excluded", "refused", "lapsed"])
    async def test_deleted_files_nothing(self, world, how):
        await self._dead(world, how)

        outcomes = await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK)))

        assert outcomes == [REFLECTED]
        assert await _drafts(world) == []

    @pytest.mark.parametrize("how", ["excluded", "refused", "lapsed"])
    async def test_moved_files_its_new_day_only(self, world, how):
        await self._dead(world, how)

        outcomes = await _told(
            world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED))
        )

        assert outcomes == [REFLECTED, ROUTED]
        assert await _drafts(world) == [[("meter_added", D2.isoformat())]]

    @pytest.mark.parametrize("how", ["excluded", "refused", "lapsed"])
    async def test_its_exit_tells_nothing_a_comeback_does(self, world, how):
        """The GRD never had the meter: the exit takes nothing out, the entry
        after it is the first it hears of. The row a lapsed entry leaves reads
        "to notify": it does not say the meter is in."""
        await self._dead(world, how)

        outcomes = await _told(world, _exit(world, D2), _entry(world, D3))

        assert outcomes == [REFLECTED, ROUTED]
        assert await _drafts(world) == [[("meter_added", D3.isoformat())]]

    async def test_an_exit_after_a_pair_that_lapsed(self, world):
        """The meter is in; its exit and its comeback lapsed together, and left
        the newest row "to notify". A later exit takes it out all the same."""
        await _active(world)
        pair = await _filed(world, _exit(world, D1), _entry(world, D2))
        await _send(world, pair)
        await _step(world, pair, "missing_info")
        await _step(world, pair, "lapsed")
        await _sync(world, pair.id)

        assert await _told(world, _exit(world, D3)) == [ROUTED]

    @pytest.mark.parametrize("day", [D3 - ONE, D3 + ONE])
    async def test_a_comeback_moved_after_a_pair_never_told(self, world, day):
        """In then out, both refused; the comeback sent, then moved: a new day,
        like any other sent step's."""
        pair = await _filed(world, _entry(world, D1), _exit(world, D2))
        await _send(world, pair)
        await _answer(world, pair, "review_ack")
        await _answer(world, pair, "refusal")
        back = await _filed(world, _entry(world, D3))
        await _send(world, back)

        outcomes = await _told(
            world, *_corrected(world, "c", ("out", D3, TAKEN_BACK), ("in", day, MOVED))
        )

        assert outcomes == [ROUTED, ROUTED]
        (held,) = await _drafts(world)
        assert sorted(held) == [
            ("meter_added", day.isoformat()),
            ("meter_removed", D3.isoformat()),
        ]

    async def test_moved_ahead_of_steps_the_grd_has(self, world):
        """Lapsed; its exit skipped, the comeback after it sent since. That one
        is taken back first: its take-back, live in the draft, does not make
        the moved entry a known one, and the exit now ends something."""
        await self._dead(world, "lapsed")
        assert await _told(world, _exit(world, D2)) == [REFLECTED]
        back = await _filed(world, _entry(world, D3))
        await _send(world, back)

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D3, TAKEN_BACK),
                ("in", D2, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D1 + ONE, MOVED),
                ("out", D2, MOVED),
                ("in", D3, MOVED),
            ),
        )

        assert outcomes == [ROUTED, REFLECTED, REFLECTED, ROUTED, ROUTED, ROUTED]
        (held,) = await _drafts(world)
        assert sorted(held) == [
            ("meter_added", (D1 + ONE).isoformat()),
            ("meter_removed", D2.isoformat()),
        ]

    async def test_moved_it_takes_no_later_step_s_deferral(self, world):
        """Lapsed; its exit skipped, the comeback after it deferred in a draft.
        The correction's first take-back there is the comeback's, not its own."""
        await self._dead(world, "lapsed")
        assert await _told(world, _exit(world, D2)) == [REFLECTED]
        draft = await _filed(world, _entry(world, D3))
        await _defer(world, draft, kind="meter_added")

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D3, TAKEN_BACK),
                ("in", D2, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D1 + ONE, MOVED),
                ("out", D2, MOVED),
                ("in", D3, MOVED),
            ),
        )

        (held,) = await _drafts(world)
        assert sorted(held) == sorted(
            [
                ("meter_added", (D1 + ONE).isoformat()),
                ("meter_removed", D2.isoformat()),
                ("meter_added", D3.isoformat(), "deferred"),
            ]
        )

    async def test_an_older_crm_without_a_correction_id(self, world):
        await self._dead(world, "excluded")

        outcomes = await _told(world, _exit(world, D1, reason=TAKEN_BACK), _exit(world, D3))

        assert outcomes == [REFLECTED, REFLECTED]  # nor does its later exit
        assert await _drafts(world) == []

    async def test_excluded_it_stays_out_when_another_step_moves(self, world):
        """The meter active; its exit sent, its comeback excluded. The exit
        moved: the comeback is announced again on its day, still excluded."""
        await _active(world)
        out = await _filed(world, _exit(world, D1))
        await _send(world, out)
        back = await _filed(world, _entry(world, D2))
        await _exclude(world, back, D2)
        await _step(world, back, "cancelled")

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D2, TAKEN_BACK),
                ("in", D1, TAKEN_BACK),
                ("out", D1 + ONE, MOVED),
                ("in", D2, MOVED),
            ),
        )

        assert outcomes == [REFLECTED, ROUTED, ROUTED, REFLECTED]
        assert await _drafts(world) == [
            [("meter_added", D1.isoformat()), ("meter_removed", (D1 + ONE).isoformat())]
        ]

    async def test_excluded_with_its_entry_it_comes_back_with_it(self, world):
        """In and out excluded together; the entry moved is a new step, and
        the exit that only followed it is announced with it."""
        procedure = await _filed(world, _entry(world, D1))
        await _filed(world, _exit(world, D3))
        await _exclude(world, procedure, D1, D3)
        await _step(world, procedure, "cancelled")

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", D3, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D2, MOVED),
                ("out", D3, MOVED),
            ),
        )

        assert outcomes == [REFLECTED, REFLECTED, ROUTED, ROUTED]
        assert await _drafts(world) == [
            [("meter_added", D2.isoformat()), ("meter_removed", D3.isoformat())]
        ]

    async def test_refused_then_filed_again_it_is_taken_back(self, world):
        """The refused entry filed again on the same day is with the GRD: the
        dead one of that day says nothing any more."""
        await self._dead(world, "refused")
        again = await _filed(world, _entry(world, D1))
        await _send(world, again)

        outcomes = await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK)))

        assert outcomes == [ROUTED]
        assert await _drafts(world) == [[("meter_removed", D1.isoformat())]]


class TestAStepSkippedAfterOne:
    """The step after one the GRD was never told was never filed (the comeback
    of a meter whose exit was excluded: it is there). Corrected, it says no
    more than when it was announced."""

    async def _exit_excluded(self, world: World) -> None:
        await _active(world)
        out = await _filed(world, _exit(world, D1))
        await _exclude(world, out, D1)
        await _step(world, out, "cancelled")
        assert await _told(world, _entry(world, D2)) == [REFLECTED]

    async def test_the_gap_deleted(self, world):
        await self._exit_excluded(world)

        outcomes = await _told(
            world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", D1, TAKEN_BACK))
        )

        assert outcomes == [REFLECTED, REFLECTED]
        assert await _drafts(world) == []

    async def test_the_comeback_moved(self, world):
        await self._exit_excluded(world)

        outcomes = await _told(
            world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", D3, MOVED))
        )

        assert outcomes == [REFLECTED, REFLECTED]
        assert await _drafts(world) == []

    async def test_the_exit_moved_is_told_and_its_comeback_with_it(self, world):
        await self._exit_excluded(world)

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D2, TAKEN_BACK),
                ("in", D1, TAKEN_BACK),
                ("out", D1 + ONE, MOVED),
                ("in", D2, MOVED),
            ),
        )

        assert outcomes == [REFLECTED, REFLECTED, ROUTED, ROUTED]
        assert await _drafts(world) == [
            [("meter_removed", (D1 + ONE).isoformat()), ("meter_added", D2.isoformat())]
        ]

    async def test_the_exit_of_an_excluded_comeback_while_the_first_is_to_come(self, world):
        """Out on D1, sent; its comeback excluded: the exit after it takes
        nothing out, though the row is active until D1."""
        await _active(world)
        out = await _filed(world, _exit(world, D1))
        await _send(world, out)
        await _sync(world, out.id)
        back = await _filed(world, _entry(world, D2))
        await _exclude(world, back, D2)

        assert await _told(world, _exit(world, D3)) == [REFLECTED]
        assert [d for d in await _drafts(world) if d] == []

    async def test_the_exit_of_a_refused_entry_moved(self, world):
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        await _answer(world, entry, "review_ack")
        await _answer(world, entry, "refusal")
        await _sync(world, entry.id)
        assert await _told(world, _exit(world, D2)) == [REFLECTED]

        outcomes = await _told(
            world, *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D3, MOVED))
        )

        assert outcomes == [REFLECTED, REFLECTED]
        assert await _drafts(world) == []

    async def test_a_comeback_excluded_along_with_an_exit_since_deleted(self, world):
        """In sent; out then in again excluded together (no gap to tell). The
        first record deleted: the comeback is now how the meter comes in."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        draft = await _filed(world, _exit(world, D2))
        await _filed(world, _entry(world, D3))
        await _exclude(world, draft, D2, D3)
        await _step(world, draft, "cancelled")

        outcomes = await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D3, TAKEN_BACK),
                ("in", D2, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D3, TAKEN_BACK),
            ),
        )

        assert outcomes == [REFLECTED, REFLECTED, ROUTED, ROUTED]
        assert await _drafts(world) == [
            [("meter_removed", D1.isoformat()), ("meter_added", D3.isoformat())]
        ]

    async def test_moved_away_then_back_on_the_excluded_day(self, world):
        """Its day moved, the excluded step is a step no more: back on that
        day it is a new one."""
        procedure = await _filed(world, _entry(world, D1))
        await _exclude(world, procedure, D1)
        await _step(world, procedure, "cancelled")

        await _told(world, *_corrected(world, "c1", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))
        await _told(world, *_corrected(world, "c2", ("out", D2, TAKEN_BACK), ("in", D1, MOVED)))

        assert await _drafts(world) == [[("meter_added", D1.isoformat())]]


# -- a corrective that never reached the GRD --------------------------------------------------


async def _put_down(world: World, procedure: DossierModel, how: str) -> None:
    """The procedure's changes, told to the GRD for nothing or not at all."""
    if how == "excluded":
        for change in await changes(world, procedure.id):
            change.status = int(ChangeStatus.EXCLUDED)
            change.payload_json = {**change.payload_json, "excluded": {"reason": "by hand"}}
        await world.session.flush()
        await _sync(world, procedure.id)
    elif how == "cancelled":
        await _step(world, procedure, "cancelled")
    else:
        await _send(world, procedure)
        if how == "refused":
            if (await dossier(world, procedure.id)).variant == "full":
                await _answer(world, procedure, "review_ack")
            await _answer(world, procedure, "refusal")
        else:
            await _step(world, procedure, "missing_info")
            await _step(world, procedure, "lapsed")
    await _sync(world, procedure.id)


def _with_its_exit(
    world: World, correction: str, was: datetime.date, now_on: datetime.date, leaves: datetime.date
) -> list[CoreEvent]:
    """An entry moved, its exit announced again on the same day."""
    return _corrected(
        world,
        correction,
        ("in", leaves, TAKEN_BACK),
        ("out", was, TAKEN_BACK),
        ("in", now_on, MOVED),
        ("out", leaves, MOVED),
    )


def _in(day: datetime.date) -> tuple:
    return "meter_added", day.isoformat()


def _out(day: datetime.date) -> tuple:
    return "meter_removed", day.isoformat()


@pytest.mark.parametrize("how", ["excluded", "cancelled", "refused", "lapsed"])
async def test_an_exit_put_down_with_a_corrective_stays_out(world, how):
    """The GRD keeps the entry on its first day: the exit put down beside the
    entry's new one had a meter to take out, and was put down for itself. The
    entry moved again does not bring it back; its own day does."""
    await _send(world, await _filed(world, _entry(world, D1)))
    await _filed(world, _exit(world, D3))
    await _told(world, *_with_its_exit(world, "c1", D1, D2, D3))
    await _put_down(world, (await procedures(world))[-1], how)
    last = D2 + 10 * ONE

    await _told(world, *_with_its_exit(world, "c2", D2, last, D3))
    assert await _drafts(world) == [[_out(D1), _in(last)]]

    await _told(world, *_corrected(world, "c3", ("in", D3, TAKEN_BACK), ("out", D3 + ONE, MOVED)))
    assert await _drafts(world) == [[_out(D1), _in(last), _out(D3 + ONE)]]


@pytest.mark.parametrize("how", ["excluded", "cancelled", "refused", "lapsed"])
@pytest.mark.parametrize("kind", ["in", "out"])
class TestACorrectiveThatNeverReachedTheGrd:
    """A step the GRD has, moved in the CRM; the corrective put down. The GRD
    keeps the step on its first day: the next correction is read against it."""

    WAS, MOVED_TO = D2, D2 + 10 * ONE

    async def _setting(self, world: World, kind: str, how: str) -> DossierModel:
        """The procedure of the step the GRD has, its first move put down."""
        if kind == "out":
            await _active(world)
        step = _entry if kind == "in" else _exit
        sent = await _filed(world, step(world, self.WAS))
        await _send(world, sent)
        await _told(world, *self._move(world, kind, "c1", self.WAS, self.MOVED_TO))
        await _put_down(world, (await procedures(world))[-1], how)
        assert await _drafts(world) in ([], [[]])
        return sent

    @staticmethod
    def _move(world: World, kind: str, correction: str, was, now_on, *, reason: str = MOVED):
        back = "out" if kind == "in" else "in"
        return _corrected(world, correction, (back, was, TAKEN_BACK), (kind, now_on, reason))

    def _pair(self, kind: str, day: datetime.date) -> list[tuple]:
        """The step the GRD has taken back, and its new day."""
        step, back = ("meter_added", "meter_removed")[:: 1 if kind == "in" else -1]
        return [(back, self.WAS.isoformat()), (step, day.isoformat())]

    @pytest.mark.parametrize("day", [D2 + 20 * ONE, D2 - 20 * ONE], ids=["later", "earlier"])
    async def test_moved_again(self, world, kind, how, day):
        await self._setting(world, kind, how)

        outcomes = await _told(world, *self._move(world, kind, "c2", self.MOVED_TO, day))

        assert outcomes == [ROUTED, ROUTED]
        assert await _drafts(world) == [self._pair(kind, day)]
        (_family, _status, _held) = (await _standing(world))[-1]
        back, moved = [
            c
            for c in await changes(world, (await procedures(world))[-1].id)
            if c.status == int(ChangeStatus.ATTACHED)
        ]
        assert await bound_to(world.session, back) == [moved]  # halves of one step

    async def test_moved_back_on_its_first_day(self, world, kind, how):
        await self._setting(world, kind, how)

        await _told(world, *self._move(world, kind, "c2", self.MOVED_TO, self.WAS))

        assert await _drafts(world) == []

    async def test_deleted(self, world, kind, how):
        await self._setting(world, kind, how)
        back = "out" if kind == "in" else "in"

        await _told(world, *_corrected(world, "c2", (back, self.MOVED_TO, TAKEN_BACK)))

        assert await _drafts(world) == [self._pair(kind, self.WAS)[:1]]

    async def test_announced_again_unchanged_it_stays_put_down(self, world, kind, how):
        """Another correction, of a step before it: the one put down is on the
        same day, and says no more than the last time."""
        await self._setting(world, kind, how)

        await _told(
            world,
            *self._move(world, kind, "c2", self.MOVED_TO, self.MOVED_TO, reason=TAKEN_BACK),
        )

        assert await _drafts(world) == []

    async def test_moved_and_put_down_twice(self, world, kind, how):
        await self._setting(world, kind, how)
        twice, last = D2 + 15 * ONE, D2 + 25 * ONE
        await _told(world, *self._move(world, kind, "c2", self.MOVED_TO, twice))
        await _put_down(world, (await procedures(world))[-1], how)

        await _told(world, *self._move(world, kind, "c3", twice, last))

        assert await _drafts(world) == [self._pair(kind, last)]


class TestWhatARefusalTakesAlong:
    """An entry refused never put the meter in: the exit still waiting removes
    nothing. Unless the GRD has the meter by another step."""

    async def _refuse(self, world: World, procedure: DossierModel) -> None:
        if (await dossier(world, procedure.id)).variant == "full":
            await _answer(world, procedure, "review_ack")
        await _answer(world, procedure, "refusal")
        await _sync(world, procedure.id)

    async def test_the_exit_of_a_refused_entry_comes_back_with_its_new_day(self, world):
        """The exit waits in a draft of its own: excluded with the refusal, it
        goes along with the entry once that one is moved."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        out = await _filed(world, _exit(world, D3))
        assert out.id != entry.id
        await self._refuse(world, entry)
        assert await _drafts(world) == []

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", D3, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D2, MOVED),
                ("out", D3, MOVED),
            ),
        )

        assert await _drafts(world) == [
            [("meter_added", D2.isoformat()), ("meter_removed", D3.isoformat())]
        ]

    async def test_a_refused_corrective_leaves_the_exit(self, world):
        """The GRD has the meter since D1, whatever it says of the new day."""
        await _send(world, await _filed(world, _entry(world, D1)))
        await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        await _filed(world, _exit(world, D3))

        await self._refuse(world, corrective)

        assert await _drafts(world) == [[("meter_removed", D3.isoformat())]]

    async def test_a_refused_corrective_of_an_exit_leaves_the_next_one(self, world):
        """Its first half gives the meter back: an addition, no entry."""
        await _active(world)
        await _send(world, await _filed(world, _exit(world, D1)))
        await _send(world, await _filed(world, _entry(world, D3)))
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D3, TAKEN_BACK),
                ("in", D1, TAKEN_BACK),
                ("out", D2, MOVED),
                ("in", D3, MOVED),
            ),
        )
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        await _filed(world, _exit(world, D3 + 30 * ONE))

        await self._refuse(world, corrective)

        assert await _drafts(world) == [[("meter_removed", (D3 + 30 * ONE).isoformat())]]


class TestACorrectiveDeferredWhole:
    """An exit the GRD has, moved, the two halves deferred: the GRD keeps the
    exit on its first day, and the comeback answers that one."""

    @pytest.mark.parametrize("day", [D2 + 10 * ONE, D2 - 10 * ONE], ids=["later", "earlier"])
    async def test_a_comeback_is_notified_without_it(self, world, day):
        await _active(world)
        await _send(world, await _filed(world, _exit(world, D2)))
        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", day, MOVED)))
        draft = (await procedures(world))[-1]
        for kind in ("meter_added", "meter_removed"):
            await _defer(world, draft, kind=kind)

        await _told(world, _entry(world, D3))

        assert (await _drafts(world))[-1][-1] == ("meter_added", D3.isoformat())


# -- the two halves of one corrected step --------------------------------------------------------


class TestTheTwoHalvesOfACorrectedStep:
    """A step the GRD has, corrected in the CRM, is two changes in the draft.
    One sent alone tells the GRD something untrue: they go together."""

    async def _bound(self, world: World, procedure: DossierModel) -> dict[tuple, list[tuple]]:
        """What goes with each change the draft notifies."""
        return {
            _step_of(c): [_step_of(o) for o in await bound_to(world.session, c)]
            for c in await changes(world, procedure.id)
            if c.status == int(ChangeStatus.ATTACHED)
        }

    async def _corrective(self, world: World) -> DossierModel:
        return (await procedures(world))[-1]

    async def test_an_entry_moved(self, world):
        sent = await _filed(world, _entry(world, D1))
        await _send(world, sent)
        await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))

        back, moved = ("meter_removed", D1), ("meter_added", D2)
        assert await self._bound(world, await self._corrective(world)) == {
            back: [moved],
            moved: [back],
        }

    async def test_an_exit_moved_its_comeback_apart(self, world):
        """The comeback answers the exit, wherever that is: deferred alone it
        leaves the correction; the correction, whichever half is named, leaves
        the comeback (it answers the exit the GRD already has)."""
        await _active(world)
        out = await _filed(world, _exit(world, D1))
        await _send(world, out)
        await _filed(world, _entry(world, D3))
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("out", D3, TAKEN_BACK),
                ("in", D1, TAKEN_BACK),
                ("out", D2, MOVED),
                ("in", D3, MOVED),
            ),
        )

        back, moved, comeback = ("meter_added", D1), ("meter_removed", D2), ("meter_added", D3)
        assert await self._bound(world, await self._corrective(world)) == {
            back: [moved],
            moved: [back],
            comeback: [],
        }

    async def test_a_record_deleted(self, world):
        """Its two steps, both with the GRD, are taken back together."""
        await _active(world)
        for core_event in (_exit(world, D1), _entry(world, D2)):
            await _send(world, await _filed(world, core_event))
        await _told(world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", D1, TAKEN_BACK)))

        one, two = ("meter_removed", D2), ("meter_added", D1)
        assert await self._bound(world, await self._corrective(world)) == {one: [two], two: [one]}

    async def test_moved_a_second_time(self, world):
        """The step of the draft moved again: still the other half."""
        sent = await _filed(world, _entry(world, D1))
        await _send(world, sent)
        await _told(world, *_corrected(world, "c1", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))
        await _told(world, *_corrected(world, "c2", ("out", D2, TAKEN_BACK), ("in", D3, MOVED)))

        back, moved = ("meter_removed", D1), ("meter_added", D3)
        assert await self._bound(world, await self._corrective(world)) == {
            back: [moved],
            moved: [back],
        }

    @pytest.mark.parametrize("last", [D1 - 20 * ONE, D2 + 10 * ONE], ids=["earlier", "later"])
    async def test_moved_a_second_time_its_exit_behind(self, world, last):
        """The entry and its exit both sent. The exit's take-back is an entry of
        the meter, filed last: it does not make the moved one known."""
        await _send(world, await _filed(world, _entry(world, D1), _exit(world, D3)))
        await _told(world, *_with_its_exit(world, "c1", D1, D2, D3))

        await _told(world, *_with_its_exit(world, "c2", D2, last, D3))

        assert await _drafts(world) == [[_out(D1), _in(last)]]

    async def test_two_steps_of_a_draft_moved_are_no_halves(self, world):
        """Nothing sent: the draft holds the meter's own steps only."""
        await _filed(world, _entry(world, D1))
        await _filed(world, _exit(world, D3))
        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", D3, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D2, MOVED),
                ("out", D3, MOVED),
            ),
        )
        # The draft its take-backs emptied is cancelled: the steps are in the next.
        draft = (await procedures(world))[-1]

        entry, exit_ = ("meter_added", D2), ("meter_removed", D3)
        assert await self._bound(world, draft) == {entry: [exit_], exit_: []}


# -- a take-back whose original the GRD holds on another day --------------------------------------


class TestATakeBackIsNoMovedStep:
    """The meter active, recorded on another day than the CRM's (the starting
    state); its exit deferred in a draft. The record's first day corrected:
    the take-back of the entry finds no entry of that day. It is no moved
    step: the exit's deferral is the exit's."""

    async def test_it_takes_no_other_step_s_deferral(self, world):
        first = await _active(world)
        (record,) = await changes(world, first.id)
        record.payload_json = {
            **record.payload_json,
            "effective_date": (DAY - 30 * ONE).isoformat(),
        }
        await world.session.flush()
        draft = await _filed(world, _exit(world, D2))
        await _defer(world, draft)
        notes: list = []

        await _told(
            world,
            *_corrected(
                world,
                "c",
                ("in", D2, TAKEN_BACK),
                ("out", DAY, TAKEN_BACK),
                ("in", DAY + 5 * ONE, MOVED),
                ("out", D2, MOVED),
            ),
            notes=notes,
        )

        (held,) = await _drafts(world)
        assert sorted(held) == sorted(
            [
                ("meter_removed", DAY.isoformat()),
                ("meter_added", (DAY + 5 * ONE).isoformat()),
                ("meter_removed", D2.isoformat(), "deferred"),
            ]
        )
        assert [n.action for n in notes] == ["deferral_carried"]
        carried = [c for c in await changes(world) if "deferral_carried" in c.payload_json]
        assert [_on(c) for c in carried] == [D2]
        assert (await dossier(world, first.id)).status == ProcedureStatus.IN_FORCE
