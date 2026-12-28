"""What is left in a draft once a correction is complete, or once a procedure
was refused, lapsed or a change excluded: only what changes something for the
GRD (``engine.tidying``). Each case is a defect the matrix found
(``correction_space.FOUND``), told in the words of its user."""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import text

from api.admin import procedures as admin_procedures
from api.admin.procedures import ProcedureService
from engine.activation import current_period
from engine.baseline import Choice, ChoiceIn, ask_key, item_key
from engine.steps import PHOTO_DAY, Step, in_before, steps_of
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from shared.const import ChangeStatus, EventOutcome, ProcedureStatus, RegulatoryStatus
from shared.models.local_models import ChangeModel, DossierModel, ModuleActivationModel
from tests.engine.test_baseline_asks import _asking_plugin
from tests.engine.test_corrected_steps import D1, D2, D3, MOVED, _drafts
from tests.engine.test_corrections import _corrected, _job, _on, _states
from tests.engine.test_effects import _answer, _to_signed
from tests.engine.test_known_entry import confirm as _confirm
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
    _step,
    _sync,
    _told,
)
from tests.engine.test_refiling import _records, _refile
from tests.engine.test_routing_phase4 import _created, _opening_plugin
from tests.engine.world import (
    EAN,
    NOW,
    World,
    add_meter,
    changes,
    dossier,
    event,
    make_world,
    procedures,
    route,
    set_subscription,
)

D4 = D3 + 10 * ONE
#: The first day of the meter's record in the CRM (``add_meter``), and the day
#: another one ended while the module was off.
START, GONE = datetime.date(2025, 6, 1), datetime.date(2026, 10, 21)


@pytest.fixture
async def world(db_session) -> World:
    return await make_world(db_session)


def _in(day: datetime.date, *more: str) -> tuple:
    return ("meter_added", day.isoformat(), *more)


def _out(day: datetime.date, *more: str) -> tuple:
    return ("meter_removed", day.isoformat(), *more)


async def _refuse(world: World, procedure: DossierModel) -> None:
    if (await dossier(world, procedure.id)).variant == "full":
        await _answer(world, procedure, "review_ack")
    await _answer(world, procedure, "refusal")
    await _sync(world, procedure.id)


async def _lapse(world: World, procedure: DossierModel) -> None:
    await _step(world, procedure, "missing_info")
    await _step(world, procedure, "lapsed")
    await _sync(world, procedure.id)


async def _change(world: World, procedure: DossierModel, day: datetime.date) -> ChangeModel:
    (found,) = [
        c
        for c in await changes(world, procedure.id)
        if _on(c) == day and c.status == int(ChangeStatus.ATTACHED)
    ]
    return found


def _service(world: World) -> ProcedureService:
    return ProcedureService(
        local_session=world.session,
        crm_session=world.session,
        crm_read=SqlEngineCrmRead(world.session),
        effects=SqlCoreEffects(world.session),
        registry=world.registry,
        region_of=lambda _code: 1,
    )


async def _exclude(world: World, procedure: DossierModel, day: datetime.date) -> None:
    """« Exclure », by the product."""
    change = await _change(world, procedure, day)
    await _service(world).exclude_change(
        world.id_community, procedure.id, change.id, reason="by hand", actor="manager-1"
    )


async def _put_off(world: World, procedure: DossierModel, day: datetime.date) -> None:
    """« Reporter », by the product."""
    change = await _change(world, procedure, day)
    await _service(world).defer_change(
        world.id_community, procedure.id, change.id, actor="manager-1"
    )


async def _post(world: World, procedure: DossierModel) -> DossierModel:
    """« Marquer comme envoyée », by the product: what is deferred goes to the
    next draft, returned."""
    procedure = await dossier(world, procedure.id)
    if procedure.status == int(ProcedureStatus.DRAFT):
        await _step(world, procedure, "ready")
    await _service(world).send(
        world.id_community,
        procedure.id,
        on=DAY,
        channel=None,
        subject=None,
        body_text=None,
        file=None,
        actor="manager-1",
    )
    (following,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
    return following


# -- a take-back that tells nothing ---------------------------------------------------------


class TestAStepThatNeverCounted:
    """The entry and the exit each sent, the entry refused: the GRD keeps the
    exit of a meter that never came."""

    async def _exit_alone(self, world: World) -> None:
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        exit_ = await _filed(world, _exit(world, D2))
        await _send(world, exit_)
        await _refuse(world, entry)

    async def test_its_deletion_files_nothing(self, world):
        """Its take-back is an entry: notified, it would bring in the meter
        the GRD has just refused."""
        await self._exit_alone(world)

        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK)))

        assert await _drafts(world) == []

    async def test_moved_it_files_nothing(self, world):
        await self._exit_alone(world)

        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D3, MOVED)))

        assert await _drafts(world) == []

    async def test_it_is_taken_back_the_day_it_counts_again(self, world):
        """Deleted, then the meter added before the day it had: the GRD would
        take it out on a day the CRM no longer has."""
        await self._exit_alone(world)
        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK)))

        await _told(world, _entry(world, D1 + ONE))

        (held,) = await _drafts(world)
        assert sorted(held) == sorted([_in(D1 + ONE), _in(D2)])


class TestAnAnswerThatComesWhileTheCorrectiveWaits:
    async def test_the_entry_lapses(self, world):
        """Its take-back has no object any more, its new day is a first entry."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        await _told(world, *_corrected(world, "c", ("out", D1, TAKEN_BACK), ("in", D2, MOVED)))
        assert await _drafts(world) == [[_out(D1), _in(D2)]]

        await _lapse(world, entry)

        assert await _drafts(world) == [[_in(D2)]]

    async def test_moved_back_where_the_grd_has_it(self, world):
        """The entry moved, the corrective sent, the entry moved back, the
        corrective refused: the GRD has it on the day the CRM says."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        corrective = await self._corrective(world, "c1", D1, D2)
        await _told(world, *_corrected(world, "c2", ("out", D2, TAKEN_BACK), ("in", D1, MOVED)))
        assert await _drafts(world) == [[_out(D2), _in(D1)]]

        await _refuse(world, corrective)

        assert await _drafts(world) == []

    async def test_moved_again_the_grd_s_own_step_is_taken_back(self, world):
        """The same, moved a second time instead: what the GRD is left with is
        the first day, and the draft takes that one back."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        corrective = await self._corrective(world, "c1", D1, D2)
        await _told(world, *_corrected(world, "c2", ("out", D2, TAKEN_BACK), ("in", D3, MOVED)))

        await _refuse(world, corrective)

        assert await _drafts(world) == [[_out(D1), _in(D3)]]

    async def test_both_sent_the_first_day_is_taken_back(self, world):
        """The second corrective is sent too when the first is refused: the GRD
        has the last day, and still the first, from which it counts the meter."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        first = await self._corrective(world, "c1", D1, D2)
        await self._corrective(world, "c2", D2, D3)

        await _refuse(world, first)

        assert await _drafts(world) == [[_out(D1)]]

    async def _corrective(
        self, world: World, correction: str, was: datetime.date, now_on: datetime.date
    ) -> DossierModel:
        await _told(
            world, *_corrected(world, correction, ("out", was, TAKEN_BACK), ("in", now_on, MOVED))
        )
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        return corrective

    async def test_the_exit_the_grd_keeps_still_ends_the_stay(self, world):
        """The exit moved, its corrective sent, then the entry moved: when the
        first corrective lapses, the GRD has the exit on its first day. It was
        announced before the entry's new day, and comes after it all the same."""
        both = await _filed(world, _entry(world, D1), _exit(world, D3))
        await _to_signed(world, both)
        await _told(
            world, *_corrected(world, "c1", ("in", D3, TAKEN_BACK), ("out", D3 - ONE, MOVED))
        )
        exit_moved = (await procedures(world))[-1]
        await _send(world, exit_moved)
        await _told(
            world,
            *_corrected(
                world,
                "c2",
                ("in", D3 - ONE, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", D2, MOVED),
                ("out", D3 - ONE, MOVED),
            ),
        )
        entry_moved = (await procedures(world))[-1]
        await _lapse(world, exit_moved)
        await _to_signed(world, entry_moved)
        for signed in (both, entry_moved):
            await _in_force(world, signed, on=max(DAY, signed.effective_date or DAY))

        assert (await _states(world))[entry_moved.id] == (
            RegulatoryStatus.AUTHORIZED,
            D2,
            D3 - ONE,
        )

    async def test_the_exit_of_a_refused_entry_waits_no_more(self, world):
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        await _filed(world, _exit(world, D2))

        await _refuse(world, entry)

        assert await _drafts(world) == []

    async def test_a_lapsed_exit_takes_its_comeback_along(self, world):
        await _active(world)
        exit_ = await _filed(world, _exit(world, D1))
        await _send(world, exit_)
        await _filed(world, _entry(world, D2))

        await _lapse(world, exit_)

        assert await _drafts(world) == []


# -- what waits with a deferred step -----------------------------------------------------------


class TestBesideADeferredStep:
    async def test_the_two_halves_of_a_sent_step_are_notified(self, world):
        """The exit deferred, the comeback sent all the same, then moved: the
        GRD has the comeback, its take-back tells it something once the exit
        is notified only. Both halves share one fate."""
        await _active(world)
        draft = await _filed(world, _exit(world, D1))
        await _defer(world, draft)
        await _told(world, _entry(world, D2))
        (held,) = await _drafts(world)
        assert held == [_out(D1, "deferred"), _in(D2, "deferred")]

        await _told(world, *_corrected(world, "c", ("out", D2, TAKEN_BACK), ("in", D3, MOVED)))

        (held,) = await _drafts(world)
        assert held == [_out(D1, "deferred"), _in(D3, "deferred")]

    async def test_a_step_after_it_that_tells_something_is_not_held(self, world):
        """In, out deferred, and the entry moved: only the exit waits."""
        entry = await _filed(world, _entry(world, D1))
        await _send(world, entry)
        draft = await _filed(world, _exit(world, D3))
        await _defer(world, draft)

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

        (held,) = await _drafts(world)
        assert sorted(held) == sorted([_out(D1), _in(D2), _out(D3, "deferred")])


# -- a draft emptied, a decision kept -----------------------------------------------------------


async def test_a_ready_draft_a_correction_empties_is_cancelled(world):
    draft = await _filed(world, _entry(world, D1), _exit(world, D2))
    await _step(world, draft, "ready")

    await _told(
        world,
        *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D1, TAKEN_BACK)),
    )

    assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED


async def test_a_step_a_manager_excluded_stays_out_when_another_moves(world):
    """In (lapsed), out excluded by hand, in again deferred. The first moved:
    the exit a manager put aside is not filed again behind their back."""
    entry = await _filed(world, _entry(world, D1))
    await _send(world, entry)
    draft = await _filed(world, _exit(world, D2))
    await _exclude(world, draft, D2)
    await _lapse(world, entry)

    await _told(
        world,
        *_corrected(
            world,
            "c",
            ("in", D2, TAKEN_BACK),
            ("out", D1, TAKEN_BACK),
            ("in", D1 - 10 * ONE, MOVED),
            ("out", D2, MOVED),
        ),
    )

    assert await _drafts(world) == [[_in(D1 - 10 * ONE)]]


async def test_a_deleted_meter_does_not_come_back_as_the_grd_was_told(world):
    """Out, its comeback sent, its first day corrected, that sent; the meter
    deleted, then the corrective refused. The exit of the deletion says nothing
    of today, but the comeback the GRD has is not to be."""
    first, last = DAY - 90 * ONE, DAY - 30 * ONE
    entry = await _filed(world, _entry(world, first))
    await _in_force(world, entry, on=await _to_signed(world, entry))
    left = await _filed(world, _exit(world, last))
    await _in_force(world, left, on=await _to_signed(world, left))
    await _send(world, await _filed(world, _entry(world, D2)))
    corrected = _corrected(
        world,
        "c",
        ("out", D2, TAKEN_BACK),
        ("in", last, TAKEN_BACK),
        ("out", first, TAKEN_BACK),
        ("in", first + 5 * ONE, MOVED),
        ("out", last, MOVED),
        ("in", D2, MOVED),
    )
    await _told(world, *corrected)
    corrective = (await procedures(world))[-1]
    await _send(world, corrective)
    today = DAY + 40 * ONE  # what is in force has taken effect
    await _told(world, _exit(world, today, reason="meter_deleted"))

    await _refuse(world, corrective)

    assert await _drafts(world) == [[_out(today)]]


async def test_a_deleted_meter_added_again_has_no_exit_the_grd_would_hear_of(world):
    """Its entry sent, the meter deleted, then created again in the CRM: the
    entry refused, only the new one is told."""
    entry = await _filed(world, _entry(world, DAY - 10 * ONE))
    await _send(world, entry)
    await _filed(world, _exit(world, DAY, reason="meter_deleted"))
    await _filed(world, _entry(world, D3))

    await _refuse(world, entry)

    assert await _drafts(world) == [[_in(D3)]]


async def test_the_comeback_of_a_deleted_meter_taken_back_is_none_to_end(world):
    """Out for the GRD. Its comeback is sent, then taken back, that sent too;
    another is sent, and the meter deleted: its exit is told, to end that last
    one. Refused, nothing is left to end."""
    for step in (_entry(world, DAY - 90 * ONE), _exit(world, DAY - 30 * ONE)):
        procedure = await _filed(world, step)
        await _in_force(world, procedure, on=await _to_signed(world, procedure))
    await _send(world, await _filed(world, _entry(world, D2)))
    await _told(world, *_corrected(world, "c", ("out", D2, TAKEN_BACK)))
    await _send(world, (await procedures(world))[-1])
    back = await _filed(world, _entry(world, D3))
    await _send(world, back)
    today = DAY + 40 * ONE  # what is in force has taken effect
    await _told(world, _exit(world, today, reason="meter_deleted"))
    assert await _drafts(world) == [[_out(today)]]

    await _refuse(world, back)

    assert await _drafts(world) == []


async def test_an_exit_filed_again_goes_with_the_entry_it_ended(world):
    """Its comeback, sent apart, is no reason to keep it: that is for a meter
    deleted, which is not to come back."""
    entry = await _filed(world, _entry(world, D1))
    await _send(world, entry)
    left = await _filed(world, _exit(world, D2))
    await _send(world, left)
    await _send(world, await _filed(world, _entry(world, D3)))
    await _lapse(world, left)
    await _refile(world, left)
    assert await _drafts(world) == [[_out(D2)]]

    await _refuse(world, entry)

    assert await _drafts(world) == []


@pytest.mark.parametrize("down", ["refused", "lapsed", "cancelled"])
async def test_a_step_put_down_for_itself_stays_out_when_an_excluded_one_moves(world, down):
    """In, out, in again in one draft; the first entry excluded, its exit with
    it, then the last one refused (or lapsed, or its draft cancelled). The
    first moved: the last did not go down with the exit, and is not filed
    again behind the back of whoever said no."""
    draft = await _filed(world, _entry(world, D1), _exit(world, D2), _entry(world, D3))
    await _exclude(world, draft, D1)
    if down == "cancelled":
        await _step(world, draft, "cancelled")
    else:
        await _send(world, draft)
        await (_refuse if down == "refused" else _lapse)(world, draft)

    await _told(
        world,
        *_corrected(
            world,
            "c",
            ("out", D3, TAKEN_BACK),
            ("in", D2, TAKEN_BACK),
            ("out", D1, TAKEN_BACK),
            ("in", D1 - 10 * ONE, MOVED),
            ("out", D2, MOVED),
            ("in", D3, MOVED),
        ),
    )

    assert await _drafts(world) == [[_in(D1 - 10 * ONE), _out(D2)]]


async def test_excluding_an_entry_leaves_no_exit_of_a_meter_that_never_came(world):
    draft = await _filed(world, _entry(world, D1), _exit(world, D2), _entry(world, D3))

    await _exclude(world, draft, D1)

    assert await _drafts(world) == [[_in(D3)]]


@pytest.mark.parametrize("verb", ["exclude", "defer"])
async def test_every_screen_showing_a_step_that_goes_along_is_told(
    db_session, tmp_path, monkeypatch, verb
):
    """The meter's exit waits in another draft than its entry: acting on the
    entry moves the exit along there, and both procedures refetch."""
    world = await make_world(db_session, plugin=_opening_plugin(tmp_path))
    draft = await _filed(world, _entry(world, D1), _exit(world, D2))
    opened = await route(world, _created(world, world.operation))
    (request,) = opened.dossiers
    (exit_,) = [c for c in await changes(world, draft.id) if _on(c) == D2]
    exit_.id_dossier = request
    await world.session.flush()
    hinted = []

    async def emit(*, resource, **_more):
        hinted.append(resource)

    monkeypatch.setattr(admin_procedures, "emit", emit)

    if verb == "exclude":
        await _exclude(world, draft, D1)
    else:
        change = await _change(world, draft, D1)
        await _service(world).defer_change(
            world.id_community, draft.id, change.id, actor="manager-1"
        )

    await world.session.refresh(exit_)
    status = ChangeStatus.EXCLUDED if verb == "exclude" else ChangeStatus.DEFERRED
    assert (exit_.id_dossier, exit_.status) == (request, status)
    assert hinted == [("dossier", draft.id), ("dossier", request)]


async def test_a_step_takes_back_its_own_day_first(world):
    """A pair deferred, the third step sent: the pair waits in the next draft,
    dated before a step the GRD has. A correction takes them back latest first:
    the third one's take-back, filed in that draft, is an entry too, but the
    second one's exit undoes the second."""
    await _active(world)
    draft = await _filed(world, _exit(world, D1))
    await _defer(world, draft)
    await _told(world, _entry(world, D2), _exit(world, D3))
    await _post(world, draft)
    assert await _drafts(world) == [[_out(D1), _in(D2)]]

    await _told(
        world,
        *_corrected(
            world,
            "c",
            ("in", D3, TAKEN_BACK),
            ("out", D2, TAKEN_BACK),
            ("in", D1, TAKEN_BACK),
            ("out", D3, MOVED),
        ),
    )

    assert await _drafts(world) == []


class _TheLastStepSentFirst:
    """In, out and back in; the first two put off, the GRD has the comeback
    alone. The next draft holds the other two."""

    async def _comeback_sent(self, world: World) -> DossierModel:
        for core_event in (_entry(world, D1), _exit(world, D2), _entry(world, D3)):
            draft = await _filed(world, core_event)
        await _put_off(world, draft, D1)
        draft = await _post(world, draft)
        assert await _drafts(world) == [[_in(D1), _out(D2)]]
        return draft

    async def _exit_deleted(self, world: World) -> None:
        """The record of the comeback deleted in the CRM: the exit before it
        goes too, the meter is in from the first day on."""
        await _told(world, *_corrected(world, "c", ("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)))

    @staticmethod
    async def _signed(world: World, procedure: DossierModel) -> datetime.date:
        if procedure.status != int(ProcedureStatus.SENT):
            return await _to_signed(world, procedure)
        if procedure.variant == "full":
            await _answer(world, procedure, "review_ack")
        await _answer(world, procedure, "approval")
        await _answer(world, procedure, "signed_return", day=DAY)
        assert procedure.effective_date is not None
        return procedure.effective_date


class TestTheLastStepSentFirst(_TheLastStepSentFirst):
    @pytest.mark.parametrize("put_off", [False, True], ids=["attached", "put off"])
    async def test_moved_its_new_day_goes_with_its_take_back(self, world, put_off):
        """The exit excluded by hand, the first entry still waiting: the meter
        would be in on the new day with that entry. The GRD does not have it:
        told only that the comeback is off, it would take the meter out."""
        draft = await self._comeback_sent(world)
        await _exclude(world, draft, D2)
        if put_off:
            await _put_off(world, draft, D1)

        await _told(world, *_corrected(world, "c", ("out", D3, TAKEN_BACK), ("in", D4, MOVED)))

        first = _in(D1, "deferred") if put_off else _in(D1)
        assert await _drafts(world) == [[first, _out(D3), _in(D4)]]
        (back, moved) = [c for c in await changes(world, draft.id) if _on(c) in (D3, D4)]
        assert moved.payload_json["corrects"] == back.id

        # Moved again, and again, before anything is sent: still the two together.
        for n, (was, to) in enumerate([(D4, D4 + 10 * ONE), (D4 + 10 * ONE, D4 + 5 * ONE)]):
            again = _corrected(world, f"d{n}", ("out", was, TAKEN_BACK), ("in", to, MOVED))
            await _told(world, *again)

            assert await _drafts(world) == [[first, _out(D3), _in(to)]]
            assert (await _change(world, draft, to)).payload_json["corrects"] == back.id

    async def test_an_exit_on_the_day_of_the_comeback_deleted_is_an_exit(self, world):
        """The first entry sent too: the comeback changes nothing for the GRD,
        and its deletion files nothing. Then the meter leaves on that very day:
        an exit alone would only take the comeback back."""
        draft = await self._comeback_sent(world)
        await _put_off(world, draft, D2)
        await _post(world, draft)
        await self._exit_deleted(world)
        assert await _drafts(world) == []

        await _filed(world, _exit(world, D3))

        assert await _drafts(world) == [[_out(D3), _out(D3)]]
        backs = [c.payload_json.get("takes_back") for c in await changes(world) if _on(c) == D3]
        assert len([b for b in backs[-2:] if b is not None]) == 1

    async def test_the_meter_is_out_from_that_day(self, world):
        """The comeback's take-back waits beside the first entry, the exit is
        filed beside them; all of it takes effect."""
        await self._comeback_sent(world)
        await self._exit_deleted(world)
        await _filed(world, _exit(world, D3))
        assert await _drafts(world) == [[_in(D1), _out(D3), _out(D3)]]

        for procedure in await procedures(world):
            effective = await self._signed(world, procedure)
            await _in_force(world, procedure, on=effective)
        for day in (D1, D3):
            await _job(world, day)

        (state,) = (await _states(world)).values()
        assert state == (RegulatoryStatus.ENDED, D1, D3 - ONE)

    async def test_that_exit_waits_with_an_entry_put_off(self, world):
        """The GRD has the comeback alone: that one taken back, it does not
        have the meter, and nothing is to leave before the first entry."""
        draft = await self._comeback_sent(world)
        await _put_off(world, draft, D1)
        await self._exit_deleted(world)
        assert await _drafts(world) == [[_in(D1, "deferred"), _out(D3)]]

        await _filed(world, _exit(world, D3))

        assert await _drafts(world) == [[_in(D1, "deferred"), _out(D3), _out(D3, "deferred")]]

    async def test_a_later_exit_is_not_taken_for_the_take_back(self, world):
        """The first exit excluded by hand, the comeback deleted: its take-back
        is no exit of the meter, which leaves later."""
        draft = await self._comeback_sent(world)
        await _exclude(world, draft, D2)
        await self._exit_deleted(world)
        assert await _drafts(world) == [[_in(D1), _out(D3)]]

        await _filed(world, _exit(world, D4))

        assert await _drafts(world) == [[_in(D1), _out(D3), _out(D4)]]


class TestAnExitOnTheDayOfADeletedEntry(_TheLastStepSentFirst):
    """What becomes of that exit: the take-back of the entry is told beside it,
    and goes with it."""

    async def _beside_its_take_back(self, world: World) -> DossierModel:
        """The exit, and the entry's take-back the tidying filed again."""
        draft = await self._comeback_sent(world)
        await _put_off(world, draft, D2)
        await _post(world, draft)
        await self._exit_deleted(world)
        draft = await _filed(world, _exit(world, D3))
        assert await _drafts(world) == [[_out(D3), _out(D3)]]
        return draft

    @staticmethod
    async def _of(world: World, *, own: bool) -> ChangeModel:
        """Of the two exits of that day, the meter's own, or the take-back."""
        (found,) = [
            c
            for c in await changes(world)
            if (_on(c), c.kind, c.status) == (D3, "meter_removed", int(ChangeStatus.ATTACHED))
            and ("takes_back" in c.payload_json) is not own
            and "refiled" not in c.payload_json
        ]
        return found

    async def test_added_back_on_that_day_nothing_is_left(self, world):
        await self._beside_its_take_back(world)

        await _told(world, _entry(world, D3))

        assert await _drafts(world) == []

    async def test_its_record_deleted_nothing_is_left(self, world):
        await self._beside_its_take_back(world)

        await _told(world, *_corrected(world, "e", ("in", D3, TAKEN_BACK)))

        assert await _drafts(world) == []

    async def test_moved_only_the_new_day_is_told(self, world):
        await self._beside_its_take_back(world)

        await _told(world, *_corrected(world, "e", ("in", D3, TAKEN_BACK), ("out", D4, MOVED)))

        assert await _drafts(world) == [[_out(D4)]]

    async def test_in_two_drafts_it_is_the_exit_that_is_undone(self, db_session, tmp_path):
        """The operation's opening request takes the exit, the take-back goes
        back to the procedure it came from."""
        world = await make_world(db_session, plugin=_opening_plugin(tmp_path))
        draft = await self._comeback_sent(world)
        await _put_off(world, draft, D2)
        await _post(world, draft)
        await self._exit_deleted(world)
        (request,) = (await route(world, _created(world, world.operation))).dossiers
        assert (await _filed(world, _exit(world, D3))).id == request
        holders = {(await self._of(world, own=own)).id_dossier for own in (True, False)}
        assert request in holders and len(holders) == 2

        await _told(world, _entry(world, D3))

        assert _out(D3) not in [step for held in await _drafts(world) for step in held]

    @pytest.mark.parametrize("how", ["added back", "deleted", "moved"])
    async def test_sent_it_is_taken_back(self, world, how):
        """Both with the GRD, then the exit is no more, or on another day."""
        await _send(world, await self._beside_its_take_back(world))
        exit_ = await self._of(world, own=True)

        if how == "added back":
            await _told(world, _entry(world, D3))
        else:
            steps = [("in", D3, TAKEN_BACK), *([("out", D4, MOVED)] if how == "moved" else [])]
            await _told(world, *_corrected(world, "e", *steps))

        assert await _drafts(world) == [[_in(D3), *([_out(D4)] if how == "moved" else [])]]
        back = [c for c in await changes(world) if _on(c) == D3][-1]
        assert back.payload_json["takes_back"] == exit_.id

    async def test_both_in_force_the_meter_is_out_from_that_day(self, world):
        await self._beside_its_take_back(world)

        for procedure in await procedures(world):
            if procedure.status == int(ProcedureStatus.CANCELLED):
                continue
            effective = await self._signed(world, procedure)
            await _in_force(world, procedure, on=effective)
        for day in (D1, D3):
            await _job(world, day)

        assert (RegulatoryStatus.ENDED, D1, D3 - ONE) in (await _states(world)).values()

    async def test_lapsed_the_two_are_filed_again(self, world):
        draft = await self._beside_its_take_back(world)
        await _send(world, draft)
        await _lapse(world, draft)

        assert await _drafts(world) == []

        await _service(world).refile(
            world.id_community, draft.id, change_ids=None, actor="manager-1"
        )

        assert await _drafts(world) == [[_out(D3), _out(D3)]]
        await self._of(world, own=True)

    @pytest.mark.parametrize("how", ["added back", "deleted", "moved"])
    async def test_excluded_and_undone_the_take_back_stays(self, world, how):
        """The first entry waits, and the take-back beside it. The exit put
        aside by hand, the meter is added back on its day, or the exit's record
        deleted or moved: that undoes the exit, not the take-back."""
        draft = await self._comeback_sent(world)
        await self._exit_deleted(world)
        await _filed(world, _exit(world, D3))
        exit_ = await self._of(world, own=True)
        await _service(world).exclude_change(
            world.id_community, draft.id, exit_.id, reason="by hand", actor="manager-1"
        )
        assert await _drafts(world) == [[_in(D1), _out(D3)]]

        if how == "added back":
            await _told(world, _entry(world, D3))
        else:
            steps = [("in", D3, TAKEN_BACK), *([("out", D4, MOVED)] if how == "moved" else [])]
            await _told(world, *_corrected(world, "e", *steps))

        moved = [_out(D4)] if how == "moved" else []
        assert await _drafts(world) == [[_in(D1), _out(D3), *moved]]

        if how == "added back":
            await _told(world, *_corrected(world, "f", ("out", D3, TAKEN_BACK)))

            assert await _drafts(world) == [[_in(D1), _out(D3)]], "taken back once"

    @pytest.mark.parametrize("first_sent", [False, True], ids=["beside", "left out"])
    async def test_told_by_a_correction_it_is_an_exit_too(self, world, first_sent):
        """The record after the entry's edited, not added: the exit comes with a
        ``correction_id``. The take-back waits beside the first entry, or was
        left out as telling nothing."""
        draft = await self._comeback_sent(world)
        if first_sent:
            await _put_off(world, draft, D2)
            await _post(world, draft)
        await self._exit_deleted(world)

        await _told(world, *_corrected(world, "e", ("out", D3, MOVED)))

        first = [] if first_sent else [_in(D1)]
        assert await _drafts(world) == [[*first, _out(D3), _out(D3)]]
        await self._of(world, own=True)

    async def test_the_first_entry_moved_the_exit_is_still_one(self, world):
        """A correction takes back every step from the first moved one, and
        announces them again."""
        await self._comeback_sent(world)
        await self._exit_deleted(world)
        await _filed(world, _exit(world, D3))
        moved = D1 + 10 * ONE

        await _told(
            world,
            *_corrected(
                world,
                "e",
                ("in", D3, TAKEN_BACK),
                ("out", D1, TAKEN_BACK),
                ("in", moved, MOVED),
                ("out", D3, MOVED),
            ),
        )

        assert await _drafts(world) == [[_out(D3), _in(moved), _out(D3)]]
        await self._of(world, own=True)

    async def test_deleted_twice_the_entry_is_not_an_exit(self, world):
        """The entry deleted, announced again by a correction (the GRD has it),
        then deleted again: its take-back tells no more than the first time."""
        draft = await self._comeback_sent(world)
        await _put_off(world, draft, D2)
        await _post(world, draft)
        await self._exit_deleted(world)
        await _told(world, *_corrected(world, "e", ("out", D2, MOVED), ("in", D3, MOVED)))

        await _told(world, *_corrected(world, "f", ("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)))

        assert await _drafts(world) == []


@pytest.mark.parametrize("how", ["refused", "lapsed", "excluded"])
class TestAnExitOnTheDayOfAnEntryTheGrdKept(_TheLastStepSentFirst):
    """The comeback deleted in the CRM, its take-back never accepted: the GRD
    keeps it. The meter then leaves on that very day. That is an exit of the
    meter, not the take-back told again."""

    async def _put_down(self, world: World, how: str, day: datetime.date) -> None:
        """The take-back of that day, alone in the draft, never accepted."""
        (draft,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
        if how == "excluded":
            await _exclude(world, draft, day)
            return
        await _send(world, draft)
        await (_refuse if how == "refused" else _lapse)(world, draft)

    async def _kept(self, world: World, how: str) -> None:
        """The GRD has the meter in from the first day, and once more after."""
        if how == "excluded":
            draft = await self._comeback_sent(world)
            await self._exit_deleted(world)
            assert await _drafts(world) == [[_in(D1), _out(D3)]]
            await _exclude(world, draft, D3)
        else:  # the comeback goes first: once the exit is gone, it tells nothing
            for core_event in (_entry(world, D1), _exit(world, D2), _entry(world, D3)):
                await _send(world, await _filed(world, core_event))
            await _told(world, *_corrected(world, "b", ("out", D3, TAKEN_BACK)))
            assert await _drafts(world) == [[_out(D3)]]
            if how == "refused":  # with another meter's entry: an exit alone is not approved
                await _filed(world, _entry(world, D1, ean=EAN[1]))
            alone = (await procedures(world))[-1]
            await _send(world, alone)
            await (_refuse if how == "refused" else _lapse)(world, alone)
            await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK)))
            assert await _drafts(world) == [[_in(D2)]]
            draft = (await procedures(world))[-1]
        await _send(world, draft)
        assert await _drafts(world) == []
        assert (await _back_of(world, D3, "meter_removed")).never_told

    async def _all_in_force(self, world: World, *days: datetime.date) -> None:
        for procedure in await procedures(world):
            if procedure.status in (int(ProcedureStatus.DRAFT), int(ProcedureStatus.SENT)):
                effective = await self._signed(world, procedure)
                await _in_force(world, procedure, on=effective)
        for day in days:
            await _job(world, day)

    async def test_the_meter_is_out_from_that_day(self, world, how):
        await self._kept(world, how)

        await _filed(world, _exit(world, D3))

        assert await _drafts(world) == [[_out(D3)]]
        (exit_,) = [c for c in await changes(world) if c.status == int(ChangeStatus.ATTACHED)][-1:]
        assert "takes_back" not in exit_.payload_json
        await self._all_in_force(world, D1, D3)
        assert await _held(world) == [(RegulatoryStatus.ENDED, D1, D3 - ONE)]

    async def test_out_before_that_day_it_is_out_after_it(self, world, how):
        """The GRD had the meter out, then in from that very day: the exit is
        told, and no day of the comeback is left."""
        await _a_comeback_kept(world, how)

        await _filed(world, _exit(world, D3))

        assert await _drafts(world) == [[_out(D3)]]
        await self._all_in_force(world, D1, D2, D3)
        assert await _held(world) == [(RegulatoryStatus.ENDED, D1, D2 - ONE)]

    async def test_the_first_entry_sent_again_the_meter_is_out_all_the_same(self, world, how):
        """The first entry and the take-back in one request, put down together
        (the take-back alone excluded by hand); the exit arrives, then the
        request is sent again: the entry alone, the exit already says the rest."""
        await _records(world, (D1, D3))
        request = await self._comeback_sent(world)
        await self._exit_deleted(world)
        if how == "excluded":
            await _exclude(world, request, D3)
        await _send(world, request)
        await (_lapse if how == "lapsed" else _refuse)(world, request)
        await _filed(world, _exit(world, D3))
        assert await _drafts(world) == [[_out(D3)]]

        await _service(world).refile(
            world.id_community, request.id, change_ids=None, actor="manager-1"
        )

        assert await _drafts(world) == [[_out(D3), _in(D1)]]
        await self._all_in_force(world, D1, D3)
        assert await _held(world) == [(RegulatoryStatus.ENDED, D1, D3 - ONE)]

    async def test_a_later_comeback_is_told(self, world, how):
        """And stays told when a later correction tidies the draft."""
        await self._kept(world, how)
        await _filed(world, _exit(world, D3))
        await _filed(world, _entry(world, D4))
        moved = D4 + 10 * ONE

        await _told(world, *_corrected(world, "d", ("out", D4, TAKEN_BACK), ("in", moved, MOVED)))

        assert await _drafts(world) == [[_out(D3), _in(moved)]]

    async def test_lapsed_it_is_filed_again(self, world, how):
        await self._kept(world, how)
        exit_ = await _filed(world, _exit(world, D3))
        await _send(world, exit_)
        await _lapse(world, exit_)
        assert not any(await _drafts(world))

        await _service(world).refile(
            world.id_community, exit_.id, change_ids=None, actor="manager-1"
        )

        assert await _drafts(world) == [[_out(D3)]]
        assert "ends" in (await changes(world))[-1].payload_json

    async def test_sent_then_moved_earlier_the_grd_has_the_comeback_again(self, world, how):
        """That exit taken back, nothing ends the comeback the GRD kept: the
        status says so, and once more the take-back can be sent again."""
        await self._kept(world, how)
        await _send(world, await _filed(world, _exit(world, D3)))

        await _told(world, *_corrected(world, "d", ("in", D3, TAKEN_BACK), ("out", D2, MOVED)))

        assert await _drafts(world) == [[_in(D3), _out(D2)]]
        await _send(world, (await procedures(world))[-1])
        if how != "excluded":  # by hand: the manager's own decision
            back = (await _back_of(world, D3, "meter_removed")).change
            await _service(world).refile(
                world.id_community, back.id_dossier or 0, change_ids=[back.id], actor="manager-1"
            )
            assert await _drafts(world) == [[_out(D3)]]
        await self._all_in_force(world, D1, D2, D3)
        kept = [(RegulatoryStatus.ACTIVE, D3, None)] if how == "excluded" else []
        assert await _held(world) == [(RegulatoryStatus.ENDED, D1, D2 - ONE), *kept]

    async def test_filed_again_it_ends_nothing_the_grd_refused(self, world, how):
        """The exit lapsed, then the comeback itself refused after all: sent
        again, it is an exit like any other."""
        await self._kept(world, how)
        (comeback,) = [c for c in await changes(world) if c.kind == "meter_added" and _on(c) == D3]
        exit_ = await _filed(world, _exit(world, D3))
        await _send(world, exit_)
        await _lapse(world, exit_)
        await _refuse(world, await dossier(world, comeback.id_dossier or 0))

        await _service(world).refile(
            world.id_community, exit_.id, change_ids=None, actor="manager-1"
        )

        assert await _drafts(world) == [[_out(D3)]]
        assert "ends" not in (await changes(world))[-1].payload_json

    async def test_undone_nothing_is_left(self, world, how):
        await self._kept(world, how)
        await _filed(world, _exit(world, D3))

        await _told(world, *_corrected(world, "d", ("in", D3, TAKEN_BACK)))

        assert await _drafts(world) == []

    async def test_sent_then_moved_it_is_taken_back(self, world, how):
        await self._kept(world, how)
        await _send(world, await _filed(world, _exit(world, D3)))

        await _told(world, *_corrected(world, "d", ("in", D3, TAKEN_BACK), ("out", D4, MOVED)))

        assert await _drafts(world) == [[_in(D3), _out(D4)]]

    async def test_so_is_a_comeback_on_the_day_of_an_exit_it_kept(self, world, how):
        """The other way round: an exit deleted, its take-back never accepted.
        The meter leaves earlier, and comes back on that day."""
        await _send(world, await _filed(world, _entry(world, D1)))
        await _send(world, await _filed(world, _exit(world, D3)))
        await _told(world, *_corrected(world, "c", ("in", D3, TAKEN_BACK)))
        await self._put_down(world, how, D3)
        assert not any(await _drafts(world))

        await _told(world, _exit(world, D2), _entry(world, D3))

        assert await _drafts(world) == [[_out(D2), _in(D3)]]
        await self._all_in_force(world, D1, D2, D3)
        assert (RegulatoryStatus.ACTIVE, D3, None) in (await _states(world)).values()


async def _back_of(world: World, day: datetime.date, kind: str) -> Step:
    """The last take-back, of that kind, of a step of that day."""
    steps = await steps_of(world.session, world.id_community, world.operation, EAN[0])
    backs = [s for s in steps if s.takes_back is not None and s.kind == kind]
    return [s for s in backs if s.day == day.isoformat()][-1]


async def _held(world: World) -> list[tuple]:
    """The rows that say the meter is, or was, in the operation: one per
    entry, those that follow each other told as one stay."""
    there = (RegulatoryStatus.ACTIVE, RegulatoryStatus.LEAVING, RegulatoryStatus.ENDED)
    stays: list[tuple] = []
    for status, first, last in (await _states(world)).values():
        if status not in there:
            continue
        if stays and stays[-1][2] is not None and stays[-1][2] + ONE == first:
            first = stays.pop()[1]
        stays.append((status, first, last))
    return stays


async def _a_comeback_for_nothing(world: World) -> None:
    """In, out and back in, all sent; the exit lapses: the GRD has the meter in
    before the comeback, whose take-back would tell it nothing."""
    await _send(world, await _filed(world, _entry(world, D1)))
    exit_ = await _filed(world, _exit(world, D2))
    await _send(world, exit_)
    await _send(world, await _filed(world, _entry(world, D3)))
    await _lapse(world, exit_)


async def test_moved_back_then_deleted_the_comeback_leaves_nothing(world):
    """Moved, put back on its day, then deleted: its last take-back is one more
    that tells nothing, not an exit of the meter."""
    await _a_comeback_for_nothing(world)
    steps = [("out", D3, TAKEN_BACK), ("in", D4, MOVED)]
    await _told(world, *_corrected(world, "c1", *steps))
    steps = [("out", D4, TAKEN_BACK), ("in", D3, MOVED)]
    await _told(world, *_corrected(world, "c2", *steps))

    steps = [("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)]
    await _told(world, *_corrected(world, "c3", *steps))

    assert await _drafts(world) == []


@pytest.mark.parametrize("put_off", [False, True], ids=["attached", "put off"])
async def test_a_moved_comeback_filed_again_goes_with_its_take_back(world, put_off):
    """The comeback moved: neither its take-back nor its new day tells anything,
    until the exit before it is sent again. That exit undone, both go."""
    await _a_comeback_for_nothing(world)
    steps = [("out", D3, TAKEN_BACK), ("in", D4, MOVED)]
    await _told(world, *_corrected(world, "c", *steps))
    assert await _drafts(world) == []
    (exit_,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.LAPSED)]
    await _service(world).refile(world.id_community, exit_.id, change_ids=None, actor="manager-1")
    assert await _drafts(world) == [[_out(D2), _out(D3), _in(D4)]]
    if put_off:
        draft = (await procedures(world))[-1]
        await _put_off(world, draft, D2)
        held = [(_on(c), c.status) for c in await _waiting(world)]
        assert held == [(day, int(ChangeStatus.DEFERRED)) for day in (D2, D3, D4)]

    await _told(world, _entry(world, D2))

    assert await _drafts(world) == []


@pytest.mark.parametrize("sent", [False, True], ids=["waiting", "sent"])
async def test_a_take_back_handled_after_the_others_leaves_the_exit(world, sent):
    """The entry moved, the exit after it taken back and announced again; the
    take-back is set aside, and replayed once the others are filed: the meter
    still leaves on that day."""
    await _send(world, await _filed(world, _entry(world, D1)))
    exit_ = await _filed(world, _exit(world, D3))
    if sent:
        await _send(world, exit_)
    steps = [("in", D3, TAKEN_BACK), ("out", D1, TAKEN_BACK), ("in", D2, MOVED), ("out", D3, MOVED)]
    aside, *others = _flagged(_corrected(world, "c", *steps))
    await _told(world, *others, flagged=False)

    await _told(world, aside, flagged=False)

    left = [_on(c) for c in await changes(world) if c.kind == "meter_removed" and _counts(c)]
    assert left == [D3, D1]
    assert _in(D3) not in [step for held in await _drafts(world) for step in held]


def _counts(change: ChangeModel) -> bool:
    return change.status == int(ChangeStatus.ATTACHED)


async def test_deleted_then_announced_again_the_comeback_is_kept(world):
    """The exit's record edited to stay in, then to leave again: the exit is
    told, and the comeback again, never that it is cancelled."""
    await _a_comeback_for_nothing(world)
    steps = [("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)]
    await _told(world, *_corrected(world, "c1", *steps))
    assert await _drafts(world) == []

    await _told(world, *_corrected(world, "c2", ("out", D2, MOVED), ("in", D3, MOVED)))

    assert await _drafts(world) == [[_out(D2), _in(D3)]]


async def test_from_an_older_core_a_take_back_stays(world):
    """Without a ``correction_id`` nobody knows whether another event follows:
    the take-back of an entry that changed nothing stays in the draft."""
    await _a_comeback_for_nothing(world)

    await _told(world, _exit(world, D3, reason=TAKEN_BACK))

    assert await _drafts(world) == [[_out(D3)]]


async def test_an_exit_moved_onto_the_day_an_entry_left(world):
    """In, out, back in, all sent. The comeback moves later, then the exit moves
    onto the day the comeback had: its take-back there is not that exit."""
    for core_event in (_entry(world, D1), _exit(world, D2), _entry(world, D3)):
        await _send(world, await _filed(world, core_event))
    later = D3 + 10 * ONE
    await _told(world, *_corrected(world, "c", ("out", D3, TAKEN_BACK), ("in", later, MOVED)))
    assert await _drafts(world) == [[_out(D3), _in(later)]]

    await _told(
        world,
        *_corrected(
            world,
            "d",
            ("out", later, TAKEN_BACK),
            ("in", D2, TAKEN_BACK),
            ("out", D3, MOVED),
            ("in", later, MOVED),
        ),
    )

    assert await _drafts(world) == [[_out(D3), _in(D2), _out(D3), _in(later)]]


async def _a_comeback_kept(world: World, how: str) -> None:
    """In, out and back in, all sent; the comeback deleted, but not for the GRD,
    which still has the meter in from that day."""
    for core_event in (_entry(world, D1), _exit(world, D2), _entry(world, D3)):
        await _send(world, await _filed(world, core_event))
    await _told(world, *_corrected(world, "c", ("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)))
    (draft,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
    if how == "excluded":
        await _exclude(world, draft, D3)
    else:
        await _send(world, draft)
        await (_refuse if how == "refused" else _lapse)(world, draft)
    assert not any(await _drafts(world))


async def test_a_take_back_undone_is_filed_again_as_one(world):
    """In, out and back in, all sent; the comeback taken back, announced again,
    and taken back once more: the CRM has it in between, no exit of its own."""
    for core_event in (_entry(world, D1), _exit(world, D2), _entry(world, D3)):
        await _send(world, await _filed(world, core_event))
    await _told(world, _exit(world, D3))
    await _told(world, _entry(world, D3))
    assert not any(await _drafts(world))

    await _told(world, _exit(world, D3))

    assert await _drafts(world) == [[_out(D3)]]
    assert "takes_back" in (await changes(world))[-1].payload_json


async def test_so_is_one_the_tidying_had_filed_again(world):
    """The comeback deleted for nothing, then the exit before it told again:
    its take-back is back in the draft, until the meter is there again on that
    day. Taken back once more, it is no exit of the meter."""
    await _a_comeback_for_nothing(world)
    steps = [("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)]
    await _told(world, *_corrected(world, "c", *steps))
    await _told(world, _exit(world, D2))
    assert await _drafts(world) == [[_out(D2), _out(D3)]]
    await _told(world, _entry(world, D3))
    assert await _drafts(world) == [[_out(D2)]]

    await _told(world, _exit(world, D3))

    assert await _drafts(world) == [[_out(D2), _out(D3)]]
    assert "takes_back" in (await changes(world))[-1].payload_json


async def test_two_steps_of_one_day_without_a_mark_cancel_each_other(world):
    """Filed before a take-back said so: the comeback and its take-back, both
    sent, leave the meter in, as before them. It leaves later."""
    await _send(world, await _filed(world, _entry(world, D1)))
    exit_ = await _filed(world, _exit(world, D2))
    await _send(world, exit_)
    await _send(world, await _filed(world, _entry(world, D3)))
    back = await _filed(world, _exit(world, D3))
    await _send(world, back)
    await _lapse(world, exit_)
    (row,) = await changes(world, back.id)
    row.payload_json = {k: v for k, v in row.payload_json.items() if k != "takes_back"}
    await world.session.flush()

    steps = await steps_of(world.session, world.id_community, world.operation, EAN[0])

    assert in_before(D4.isoformat(), [s for s in steps if s.carried], steps) is True


@pytest.mark.parametrize("how", ["refused", "lapsed", "excluded"])
async def test_an_exit_ends_an_entry_the_grd_would_not_cancel(world, how):
    """The meter leaves on the very day of that comeback: the exit is filed, and
    stays when a later step moves. The GRD has nothing else that takes the meter
    out."""
    await _a_comeback_kept(world, how)

    await _filed(world, _exit(world, D3))
    await _told(world, _entry(world, D4))
    assert await _drafts(world) == [[_out(D3), _in(D4)]]

    moved = D4 + 10 * ONE
    await _told(world, *_corrected(world, "d", ("out", D4, TAKEN_BACK), ("in", moved, MOVED)))

    assert await _drafts(world) == [[_out(D3), _in(moved)]]


async def test_such_an_exit_lapsed_is_filed_again(world):
    await _a_comeback_kept(world, "excluded")
    exit_ = await _filed(world, _exit(world, D3))
    await _send(world, exit_)
    await _lapse(world, exit_)
    assert not any(await _drafts(world))

    await _service(world).refile(world.id_community, exit_.id, change_ids=None, actor="manager-1")

    assert await _drafts(world) == [[_out(D3)]]


async def test_such_an_exit_does_not_wait_for_an_entry_put_off(world):
    """Back in earlier, that entry put off, then out on that day: the exit
    tells the GRD something all the same."""
    await _a_comeback_kept(world, "excluded")
    earlier = D2 + 10 * ONE
    await _told(world, *_corrected(world, "e", ("in", earlier, MOVED)))
    (draft,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
    await _put_off(world, draft, earlier)

    await _filed(world, _exit(world, D3))

    waiting = {_on(c): c.status for c in await changes(world, draft.id)}
    assert waiting[earlier] == int(ChangeStatus.DEFERRED)
    assert waiting[D3] == int(ChangeStatus.ATTACHED)


async def test_a_step_moved_does_not_bring_back_one_the_grd_never_needed(world):
    """The exit excluded by hand, its comeback told the GRD nothing. The entry
    before them moves: its new day goes with its take-back, the comeback does
    not take its place."""
    await _send(world, await _filed(world, _entry(world, D1)))
    await _exclude(world, await _filed(world, _exit(world, D2)), D2)
    assert await _told(world, _entry(world, D3)) == [EventOutcome.ALREADY_REFLECTED]
    moved = D1 + 10 * ONE

    *_, comeback = await _told(
        world,
        *_corrected(
            world,
            "c",
            ("out", D3, TAKEN_BACK),
            ("in", D2, TAKEN_BACK),
            ("out", D1, TAKEN_BACK),
            ("in", moved, MOVED),
            ("out", D2, MOVED),
            ("in", D3, MOVED),
        ),
    )

    assert comeback == EventOutcome.ALREADY_REFLECTED
    assert await _drafts(world) == [[_out(D1), _in(moved)]]


@pytest.mark.parametrize("since", ["an entry", "a baseline"])
async def test_a_comeback_on_the_day_of_an_exit_deleted_is_filed(world, since):
    """The other way round: a meter in for long; out, back in and out again, the
    last one alone sent, then deleted with the comeback before it."""
    if since == "an entry":
        await _active(world)
    else:
        await add_meter(world, EAN[0])
        await _confirm(world, ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.ACTIVE))
    for core_event in (_exit(world, D1), _entry(world, D2), _exit(world, D3)):
        draft = await _filed(world, core_event)
    await _put_off(world, draft, D1)
    await _post(world, draft)
    await _told(world, *_corrected(world, "c", ("in", D3, TAKEN_BACK), ("out", D2, TAKEN_BACK)))
    assert await _drafts(world) == [[_out(D1), _in(D3)]]

    await _filed(world, _entry(world, D3))

    assert await _drafts(world) == [[_out(D1), _in(D3), _in(D3)]]


# -- a step without a day ----------------------------------------------------------------------


class TestAMeterWhoseEntryHasNoDay:
    """What an older version wrote of the baseline has none: the entry or the
    exit an answer filed, still in its draft or sent, the record of a meter
    called active. The core said it before every step that has one, and the
    drafts are tidied as after a dated entry."""

    async def _as_an_older_version(self, world: World) -> None:
        """Which kept nothing of the day the photo found."""
        for change in await changes(world):
            payload = change.payload_json or {}
            change.payload_json = {k: v for k, v in payload.items() if k != PHOTO_DAY}
        await world.session.flush()

    async def _answered(self, world: World, choice: Choice) -> DossierModel:
        """The procedure of the meter's entry, with the GRD."""
        await add_meter(world, EAN[0])
        sent = DAY if choice == Choice.IN_PROGRESS else None
        await _confirm(world, ChoiceIn(item_key(1, world.operation, EAN[0]), choice, None, sent))
        await self._as_an_older_version(world)
        (entry,) = [c for c in await changes(world) if c.kind == "meter_added"]
        assert entry.payload_json["effective_date"] is None
        procedure = await dossier(world, entry.id_dossier or 0)
        if choice == Choice.NOT_NOTIFIED:
            await _send(world, procedure)
        await _sync(world, procedure.id)
        return procedure

    async def _known(self, world: World, since: datetime.date | None) -> None:
        await add_meter(world, EAN[0])
        await _confirm(
            world,
            ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.ACTIVE, effective_date=since),
        )
        await self._as_an_older_version(world)

    @pytest.mark.parametrize("choice", [Choice.NOT_NOTIFIED, Choice.IN_PROGRESS])
    async def test_the_exit_of_a_refused_entry_is_excluded(self, world, choice):
        entry = await self._answered(world, choice)
        draft = await _filed(world, _exit(world, D2))
        assert await _drafts(world) == [[_out(D2)]]

        await _refuse(world, entry)

        (left,) = await changes(world, draft.id)
        assert left.status == int(ChangeStatus.EXCLUDED)
        assert left.payload_json["excluded"]["reason"] == "addition_refused"
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    async def test_so_is_the_exit_of_a_lapsed_one(self, world):
        entry = await self._answered(world, Choice.NOT_NOTIFIED)
        draft = await _filed(world, _exit(world, D2))

        await _lapse(world, entry)

        assert await _drafts(world) == []
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    @pytest.mark.parametrize("since", [None, DAY - 90 * ONE], ids=["undated", "dated"])
    async def test_a_lapsed_exit_takes_its_comeback_along(self, world, since):
        await self._known(world, since)
        exit_ = await _filed(world, _exit(world, D1))
        await _send(world, exit_)
        await _filed(world, _entry(world, D2))

        await _lapse(world, exit_)

        assert await _drafts(world) == []

    @pytest.mark.parametrize("since", [None, DAY - 90 * ONE], ids=["undated", "dated"])
    async def test_the_grd_s_own_exit_is_taken_back(self, world, since):
        """Moved, the corrective sent, moved again, the corrective refused."""
        await self._known(world, since)
        exit_ = await _filed(world, _exit(world, D1))
        await _send(world, exit_)
        await _told(world, *_corrected(world, "c1", ("in", D1, TAKEN_BACK), ("out", D2, MOVED)))
        corrective = (await procedures(world))[-1]
        await _send(world, corrective)
        await _told(world, *_corrected(world, "c2", ("in", D2, TAKEN_BACK), ("out", D3, MOVED)))
        assert await _drafts(world) == [[_in(D2), _out(D3)]]

        await _refuse(world, corrective)

        assert await _drafts(world) == [[_in(D1), _out(D3)]]

    async def _undated_entry(self, world: World) -> DossierModel:
        """An answer's entry, still in a draft."""
        await add_meter(world, EAN[0])
        await _confirm(world, ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.NOT_NOTIFIED))
        await self._as_an_older_version(world)
        (entry,) = [c for c in await changes(world) if c.kind == "meter_added"]
        assert entry.payload_json["effective_date"] is None
        return await dossier(world, entry.id_dossier or 0)

    async def test_its_planned_exit_is_told_after_it(self, world):
        """Still in the draft, with an exit planned: the GRD hears of both, and
        once in force the meter is in until the day before."""
        draft = await self._undated_entry(world)

        assert (await _filed(world, _exit(world, D2))).id == draft.id

        assert [_on(c) for c in await _waiting(world)] == [None, D2]
        effective = await _to_signed(world, draft)
        await _in_force(world, draft, on=effective)
        await _job(world, D2)
        assert (RegulatoryStatus.ENDED, effective, D2 - ONE) in (await _states(world)).values()

    async def test_put_off_it_keeps_its_exit_waiting(self, world):
        draft = await self._undated_entry(world)
        (entry,) = await changes(world, draft.id)
        await _service(world).defer_change(
            world.id_community, draft.id, entry.id, actor="manager-1"
        )

        await _filed(world, _exit(world, D2))

        deferred = int(ChangeStatus.DEFERRED)
        assert [(_on(c), c.status) for c in await _waiting(world)] == [
            (None, deferred),
            (D2, deferred),
        ]

    async def test_sent_again_it_stays_when_its_exit_moves(self, world):
        """Refused, then sent again, its exit planned; the exit moves: the first
        one goes, the new one is told beside the entry."""
        entry = await self._answered(world, Choice.NOT_NOTIFIED)
        await _refuse(world, entry)
        await _service(world).refile(
            world.id_community, entry.id, change_ids=None, actor="manager-1"
        )
        await _told(world, _exit(world, D2))
        assert [_on(c) for c in await _waiting(world)] == [None, D2]

        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D3, MOVED)))

        assert [_on(c) for c in await _waiting(world)] == [None, D3]

    @pytest.mark.parametrize("days", [-20, 20], ids=["earlier", "later"])
    @pytest.mark.parametrize("deferred", [False, True], ids=["attached", "put off"])
    async def test_its_start_corrected_it_is_told_on_that_day(self, world, days, deferred):
        """The CRM takes that very entry back, and announces it on its new day."""
        draft = await self._undated_entry(world)
        if deferred:
            (entry,) = await changes(world, draft.id)
            await _service(world).defer_change(
                world.id_community, draft.id, entry.id, actor="manager-1"
            )
        start = START + days * ONE

        await _told(
            world, *_corrected(world, "c", ("out", START, TAKEN_BACK), ("in", start, MOVED))
        )

        status = ChangeStatus.DEFERRED if deferred else ChangeStatus.ATTACHED
        assert [(c.kind, _on(c), c.status) for c in await _waiting(world)] == [
            ("meter_added", start, int(status))
        ]

    async def test_its_start_corrected_its_exit_stays(self, world):
        await self._undated_entry(world)
        await _filed(world, _exit(world, D2))
        start = START + 20 * ONE

        back = [("in", D2, TAKEN_BACK), ("out", START, TAKEN_BACK)]
        await _told(world, *_corrected(world, "c", *back, ("in", start, MOVED), ("out", D2, MOVED)))

        assert await _drafts(world) == [[_in(start), _out(D2)]]

    async def test_its_record_deleted_nothing_is_told(self, world):
        draft = await self._undated_entry(world)

        await _told(world, *_corrected(world, "c", ("out", START, TAKEN_BACK)))

        assert await _drafts(world) == []
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    @pytest.mark.parametrize("long", [False, True], ids=["its only record", "a later one"])
    @pytest.mark.parametrize("correction", [None, "c"], ids=["left", "edited out"])
    async def test_an_exit_on_the_day_its_record_starts_is_an_exit(self, world, correction, long):
        """The record the photo finds may be a later one of a long stay: left on
        its first day, the meter was in before it."""
        if long:
            await add_meter(world, EAN[0], start=START - 400 * ONE, end=START - ONE)
        await self._undated_entry(world)

        await _told(world, _exit(world, START, correction=correction))

        assert [_on(c) for c in await _waiting(world)] == [None, START]

    @pytest.mark.parametrize("excluded", [False, True], ids=["put off", "excluded"])
    async def test_a_later_exit_is_told(self, world, excluded):
        """Its exit and it put off, the comeback alone is sent, then deleted
        (the exit excluded by hand meanwhile, or not): its take-back is no exit
        of the meter, which leaves later."""
        draft = await self._undated_entry(world)
        (entry,) = await changes(world, draft.id)
        await _filed(world, _exit(world, D2))
        await _filed(world, _entry(world, D3))
        await _service(world).defer_change(
            world.id_community, draft.id, entry.id, actor="manager-1"
        )
        draft = await _post(world, draft)
        if excluded:
            await _exclude(world, draft, D2)
        steps = [("out", D3, TAKEN_BACK), ("in", D2, TAKEN_BACK)]
        await _told(world, *_corrected(world, "c", *steps))
        assert [_on(c) for c in await _waiting(world)] == [None, D3]

        await _told(world, _exit(world, D4))

        assert [_on(c) for c in await _waiting(world)] == [None, D3, D4]

    @pytest.mark.parametrize(
        ("in_force", "photo"),
        [(False, False), (True, False), (False, True)],
        ids=["sent", "in force", "photographed since"],
    )
    async def test_a_later_comeback_is_not_taken_for_a_take_back(self, world, in_force, photo):
        """The other way round: out, back in and out again, the last one alone
        sent, then deleted. The meter comes back later."""
        entry = await self._undated_entry(world)
        await _send(world, entry)
        if in_force:
            for answer in ("review_ack", "approval", "signed_return"):
                if answer != "review_ack" or entry.variant == "full":
                    await _answer(
                        world, entry, answer, **({"day": DAY} if answer == "signed_return" else {})
                    )
            assert entry.effective_date is not None
            await _in_force(world, entry, on=entry.effective_date)
        for core_event in (_exit(world, D1), _entry(world, D2), _exit(world, D3)):
            draft = await _filed(world, core_event)
        await _put_off(world, draft, D1)
        await _post(world, draft)
        await _told(world, *_corrected(world, "c", ("in", D3, TAKEN_BACK), ("out", D2, TAKEN_BACK)))
        await world.session.execute(  # the CRM's record, as it now has the meter: out on D1
            text("UPDATE meter_data SET end_date = :last WHERE ean = :ean"),
            {"last": D1 - ONE, "ean": EAN[0]},
        )
        assert await _drafts(world) == [[_out(D1), _in(D3)]]
        at = await self._photographed_again(world) if photo else NOW

        await _told(world, _entry(world, D4, at=at))

        drafts = await _drafts(world)
        assert _in(D4) in [step for held in drafts for step in held]
        assert photo or drafts == [[_out(D1), _in(D3), _in(D4)]]

    async def _undated_exit(self, world: World) -> DossierModel:
        """Gone while the module was off, and the GRD was not told: the exit an
        answer files, still in a draft."""
        off, on = NOW - datetime.timedelta(hours=2), NOW - datetime.timedelta(hours=1)
        await self._known(world, None)
        await set_subscription(world, active=False, at=off)
        await route(world, _entry(world, D1, ean=EAN[1], at=off))  # the period is closed
        await world.session.execute(
            text("UPDATE meter_data SET end_date = :last WHERE ean = :ean"),
            {"last": GONE - ONE, "ean": EAN[0]},
        )
        await set_subscription(world, active=True, at=on)
        await _confirm(world)
        await self._as_an_older_version(world)
        (exit_,) = await _waiting(world)
        assert (exit_.kind, _on(exit_)) == ("meter_removed", None)
        return await dossier(world, exit_.id_dossier or 0)

    async def test_the_day_of_an_exit_corrected_it_is_told_on_that_day(self, world):
        await self._undated_exit(world)
        gone = GONE + 5 * ONE

        await _told(world, *_corrected(world, "c", ("in", GONE, TAKEN_BACK), ("out", gone, MOVED)))

        assert await _drafts(world) == [[_out(gone)]]

    async def test_the_record_of_an_exit_deleted_nothing_is_told(self, world):
        draft = await self._undated_exit(world)

        await _told(world, *_corrected(world, "c", ("in", GONE, TAKEN_BACK)))

        assert await _drafts(world) == []
        assert (await dossier(world, draft.id)).status == ProcedureStatus.CANCELLED

    async def test_a_comeback_after_an_exit_without_a_day_is_told(self, world):
        await self._undated_exit(world)

        await _told(world, _entry(world, D1))

        assert [_on(c) for c in await _waiting(world)] == [None, D1]

    async def test_a_later_exit_deleted_leaves_it(self, world):
        """It and the comeback put off, the later exit alone is sent, then
        deleted: that one is taken back, not the exit without a day. All dated
        before the answer, as a manager may."""
        back, left = GONE + 5 * ONE, GONE + 10 * ONE
        draft = await self._undated_exit(world)
        (first,) = await _waiting(world)
        await _filed(world, _entry(world, back))
        await _filed(world, _exit(world, left))
        await _service(world).defer_change(
            world.id_community, draft.id, first.id, actor="manager-1"
        )
        await _post(world, draft)
        assert [_on(c) for c in await _waiting(world)] == [None, back]

        await _told(world, *_corrected(world, "c", ("in", left, TAKEN_BACK)))

        assert [(c.kind, _on(c)) for c in await _waiting(world)] == [
            ("meter_removed", None),
            ("meter_added", back),
            ("meter_added", left),
        ]

    async def test_an_exit_to_come_deleted_leaves_it(self, world):
        """Planned while the module was off, with the comeback before it: the
        annexe filed neither, and the first exit is told all the same."""
        await self._undated_exit(world)
        to_come = datetime.date.today() + 60 * ONE

        await _told(world, *_corrected(world, "c", ("in", to_come, TAKEN_BACK)))

        assert [_on(c) for c in await _waiting(world)] == [None, to_come]

    async def _photographed_again(self, world: World) -> datetime.datetime:
        """The module goes off and on, and the photo's own record says the meter
        is there, without a day. When the next events are."""
        off, on = NOW + datetime.timedelta(hours=1), NOW + datetime.timedelta(hours=2)
        await set_subscription(world, active=False, at=off)
        await route(world, _entry(world, D1, ean=EAN[1], at=off))
        await set_subscription(world, active=True, at=on)
        later = on + datetime.timedelta(minutes=1)
        await route(world, _entry(world, D1, ean=EAN[1], at=later))
        await self._found_there(world, at=later)
        return later

    async def _found_there(self, world: World, *, at: datetime.datetime) -> None:
        (entry, *_) = [c for c in await changes(world) if c.kind == "meter_added"]
        period = await _period(world)
        assert period.baseline_json is not None
        world.session.add(
            ChangeModel(
                id_community=world.id_community,
                id_sharing_operation=world.operation,
                kind="meter_added",
                subject_type=entry.subject_type,
                subject_ref=EAN[0],
                payload_json={
                    "effective_date": None,
                    "baseline": {"period": period.id, "item": "x"},
                },
                procedure_code=entry.procedure_code,
                status=int(ChangeStatus.APPLIED),
                id_dossier=int(period.baseline_json["id_dossier"]),
                detected_at=at,
            )
        )
        await world.session.flush()

    async def test_a_comeback_is_told_whatever_a_later_photo_found(self, world):
        """In and out, all sent, the entry moved since: the exit is the last
        step of the meter, not the last filed. Photographed again, the meter
        comes back after its exit."""
        await _send(world, await _filed(world, _entry(world, D1)))
        await _send(world, await _filed(world, _exit(world, D3)))
        steps = [("in", D3, TAKEN_BACK), ("out", D1, TAKEN_BACK)]
        steps += [("in", D2, MOVED), ("out", D3, MOVED)]
        await _told(world, *_corrected(world, "c", *steps))
        (draft,) = [p for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)]
        await _send(world, draft)
        later = await self._photographed_again(world)

        await _told(world, _entry(world, D4, at=later))

        assert _in(D4) in [step for held in await _drafts(world) for step in held]

    async def test_one_a_later_photo_finds_is_not_placed(self, world):
        """The module off, then on again: the exit is with the GRD since before
        the photo, which finds the meter there without a day. Before that exit,
        or back since? Nobody knows: nothing is excluded on it."""
        await _active(world)
        exit_ = await _filed(world, _exit(world, D1))
        await _send(world, exit_)
        await _sync(world, exit_.id)
        await add_meter(world, EAN[0], start=DAY, end=D1 - ONE)  # the CRM's record of it
        off, on = NOW + datetime.timedelta(hours=1), NOW + datetime.timedelta(hours=2)
        await set_subscription(world, active=False, at=off)
        await route(world, _entry(world, D1, ean=EAN[1], at=off))
        await set_subscription(world, active=True, at=on)
        later = on + datetime.timedelta(minutes=1)
        await _filed(world, _entry(world, D2, at=later))
        (held,) = await _drafts(world)
        (entry, *_) = [c for c in await changes(world) if c.kind == "meter_added"]
        world.session.add(
            ChangeModel(
                id_community=world.id_community,
                id_sharing_operation=world.operation,
                kind="meter_added",
                subject_type=entry.subject_type,
                subject_ref=EAN[0],
                payload_json={
                    "effective_date": None,
                    "baseline": {"period": (await _period(world)).id, "item": "x"},
                },
                procedure_code=entry.procedure_code,
                status=int(ChangeStatus.APPLIED),
                id_dossier=entry.id_dossier,
                detected_at=later,
            )
        )
        await world.session.flush()

        await _lapse(world, exit_)

        assert held == [_in(D2)]
        assert await _drafts(world) == [held]


@pytest.mark.parametrize("answered", ["first", "since"])
async def test_a_comeback_set_aside_before_the_answer_leaves_the_next_one(world, answered):
    """The photo finds the meter gone. Its comeback is excluded by hand, then
    planned for another day. Whatever the answer finds that nobody touched:
    ``test_baseline_matrix.py``."""
    off, on = NOW - datetime.timedelta(hours=2), NOW - datetime.timedelta(hours=1)
    key = item_key(1, world.operation, EAN[0])
    await add_meter(world, EAN[0])
    await _confirm(world, ChoiceIn(key, Choice.ACTIVE))
    await set_subscription(world, active=False, at=off)
    await route(world, _entry(world, D1, ean=EAN[1], at=off))  # the period is closed
    await world.session.execute(
        text("UPDATE meter_data SET end_date = :last WHERE ean = :ean"),
        {"last": GONE - ONE, "ean": EAN[0]},
    )
    await set_subscription(world, active=True, at=on)
    if answered == "first":
        await _confirm(world, ChoiceIn(key, Choice.NOT_NOTIFIED))
    await _exclude(world, await _filed(world, _entry(world, D1)), D1)

    await _told(world, _entry(world, D2))
    if answered == "since":
        await _confirm(world, ChoiceIn(key, Choice.NOT_NOTIFIED))

    assert [_on(c) for c in await _waiting(world)] == [None, D2]


class TestWhatWaitedWhenTheBaselineIsAnswered:
    """What the answer finds in the drafts goes on as it was."""

    async def _answer_not_notified(self, world: World) -> None:
        await _confirm(world, ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.NOT_NOTIFIED))

    async def test_an_exit_put_off_stays_put_off(self, world):
        """With the comeback that waits with it; the entry is told."""
        await add_meter(world, EAN[0])
        draft = await _filed(world, _exit(world, D1))
        await _filed(world, _entry(world, D2))
        await _put_off(world, draft, D1)

        await self._answer_not_notified(world)

        entry, exit_, back = await _waiting(world)
        deferred = int(ChangeStatus.DEFERRED)
        assert [(_on(c), c.status) for c in (entry, exit_, back)] == [
            (None, int(ChangeStatus.ATTACHED)),
            (D1, deferred),
            (D2, deferred),
        ]
        assert exit_.payload_json["deferred"]["by"] == "manager-1"
        assert back.payload_json["deferred"]["waits_with"] == exit_.id

    async def test_both_halves_of_a_correction_stay_together(self, world):
        """The exit was with the GRD, and moved since."""
        await add_meter(world, EAN[0])
        sent = await _filed(world, _exit(world, D2))
        await _send(world, sent)
        await _told(world, *_corrected(world, "c", ("in", D2, TAKEN_BACK), ("out", D3, MOVED)))

        await self._answer_not_notified(world)

        entry, back, moved = await _waiting(world)
        assert [_on(c) for c in (entry, back, moved)] == [None, D2, D3]
        (told,) = await changes(world, sent.id)
        assert back.payload_json["takes_back"] == told.id
        assert moved.payload_json["corrects"] == back.id

    async def test_a_step_keeps_the_event_it_comes_from(self, world):
        await add_meter(world, EAN[0])
        event_ = _exit(world, D2)
        await _told(world, event_)

        await self._answer_not_notified(world)

        held = [c for c in await changes(world) if c.source_event_id == event_.event_id]
        assert held == (await _waiting(world))[1:]

    async def _photographed_since(
        self,
        world: World,
        day: datetime.date,
        *,
        still: bool = False,
        sent: bool = False,
        back: datetime.date | None = None,
    ) -> None:
        """An exit on ``day`` waits (or is ``sent``), of a meter whose entry the
        annexe never heard of; the module goes off and on, and the photo finds
        the meter. ``still``: the CRM has that exit; ``back``: and the meter
        back since that day."""
        await route(world, event(world, "operation.renamed"))  # no meter yet
        await add_meter(world, EAN[0], end=day - datetime.timedelta(days=1) if still else None)
        if back is not None:
            await add_meter(world, EAN[0], start=back)
        draft = await _filed(world, _exit(world, day))
        if sent:
            await _send(world, draft)
        off, on = NOW + datetime.timedelta(hours=1), NOW + datetime.timedelta(hours=2)
        await set_subscription(world, active=False, at=off)
        await route(world, _entry(world, D1, ean=EAN[1], at=off))  # the period is closed
        await set_subscription(world, active=True, at=on)
        await self._answer_not_notified(world)

    async def test_an_exit_planned_before_the_photo_is_told_after_the_entry(self, world):
        await self._photographed_since(world, D2, still=True)

        assert [_on(c) for c in await _waiting(world)] == [None, D2]

    async def test_an_exit_the_grd_has_stays_where_it_was_said(self, world):
        await self._photographed_since(world, D2, still=True, sent=True)

        (told, *_), (entry,) = await changes(world), await _waiting(world)
        assert (_on(told), _on(entry)) == (D2, None)
        assert "announced_again" not in told.payload_json

    async def test_an_exit_the_crm_has_no_more_is_taken_back(self, world):
        """Taken back while the module was off: the annexe files its take-back
        when the module comes back (``engine.reconcile``), and the next exit is
        filed."""
        await self._photographed_since(world, D2)

        assert [_on(c) for c in await _waiting(world)] == [None]
        await _filed(world, _exit(world, D3, at=NOW + datetime.timedelta(hours=3)))
        assert [_on(c) for c in await _waiting(world)] == [None, D3]

    async def test_an_exit_gone_by_before_the_photo_is_told_before_it(self, world):
        """It came back while the module was off."""
        await self._photographed_since(world, GONE, still=True, back=GONE + 5 * ONE)

        assert [_on(c) for c in await _waiting(world)] == [GONE, None]

    async def test_an_exit_put_beside_the_request_of_the_operation_joins_it(
        self, db_session, tmp_path
    ):
        """The operation was not notified either: its request takes the meter,
        and the exit filed on its own meanwhile, whose draft goes."""
        world = await make_world(db_session, plugin=_asking_plugin(tmp_path))
        await add_meter(world, EAN[0])
        alone = await _filed(world, _exit(world, D2))

        await _confirm(
            world,
            ChoiceIn(ask_key("FAKE_OPENING", world.operation), Choice.NOT_NOTIFIED),
            ChoiceIn(ask_key("FAKE_ANNOUNCE", None), Choice.ACTIVE),
            ChoiceIn(item_key(1, world.operation, EAN[0]), Choice.NOT_NOTIFIED),
        )

        waiting = await _waiting(world)
        assert {c.procedure_code for c in waiting} == {"FAKE_OPENING"}
        (request,) = {c.id_dossier for c in waiting}
        view = await _service(world).procedure(world.id_community, request or 0)
        assert [c["kind"] for c in view["changes"]] == [
            "operation_created",
            "meter_added",
            "meter_removed",
        ]
        assert (await dossier(world, alone.id)).status == ProcedureStatus.CANCELLED


async def _waiting(world: World) -> list[ChangeModel]:
    """What the drafts hold, deferred or not, in the order filed."""
    drafts = {p.id for p in await procedures(world) if p.status == int(ProcedureStatus.DRAFT)}
    held = (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))
    return [c for c in await changes(world) if c.id_dossier in drafts and c.status in held]


async def _period(world: World) -> ModuleActivationModel:
    found = await current_period(world.session, world.id_community)
    assert found is not None
    return found
