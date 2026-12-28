"""What the core shows of each filed subject: the episodes the annexe writes.

Spec, « Cycle de vie et répercussion sur le CRM » (the badge table) and
« Écriture des effets ». A change about a meter or a key of an operation has a
row in the core's ``regulatory_link_status`` (an *episode*), and the row says
where the procedure carrying the change stands:

- an addition (a meter, an installation, a key) OWNS its row, keyed by the
  procedure where it was first filed, the row's origin, and by its number
  there: a procedure where a meter leaves and comes back has a row per stay
  (``_stay_number``). A deferral moves the change to another procedure, never
  the row. One the baseline filed owns the row the baseline confirmation wrote;
- a removal MOVES the row of what it removes: the addition's, or the one the
  baseline or an earlier procedure left in the core;
- a key that takes effect ends the operation's previous key.

Each change pins the row it owns or moves in ``payload_json["episode"]``, once,
the first time it is planned: the identity never depends on where the change
sits later, on what became of the others, nor on what the core holds by then.

``plan`` gives each row one absolute value and returns the writes that differ
from the core, so planning twice writes nothing the second time.

**A meter's rows** are read from its timeline, all its moves in the order they
were announced (``engine.timeline``). What each change brings to it:

====================================  =======================================
change, its procedure's step          the move
====================================  =======================================
attached, draft or ready; deferred    still to come; an entry alone: 1 to notify
attached, a "sent" step               still to come; an entry alone: the
                                      plugin's 2/3/4, dated once signed
in force (attached or applied)        from max(effect date, own day)
                                      (``effect_day``): 4 until then, 5 from
                                      then, 6 once an exit is planned, 7 after
refused                               none; an entry's row: 8 refused
excluded, compensated, cancelled      none; an entry's row: 9 withdrawn
attached in a lapsed procedure        none; an entry's row: 1 to notify
====================================  =======================================

**A key's row** says what its own change says, and is ended the day before the
key replacing it takes effect (``_key_state``).

A change in force before this engine (no ``effect_day``) keeps the row the core
holds, unless a later one moves it. ``valid_to`` is the last day in the
operation, like ``meter_data.end_date``: a meter leaving on E and joining
another operation on E occupies each on consecutive days.

The engine decides which rows, statuses and dates; the plugin only says which
regulatory status each of its "sent" steps means
(``RegulatorPlugin.episode_status``).

A procedure that ends its operation (``ends_operation``, PARTAGE_FIN v2)
files, as it goes in force, the removal of every meter the operation still
holds (so each row ends the day before the effect date, like any removal),
ends the operation's key the same day, and cancels the operation's open
drafts: nothing is left to notify for it.

``sync`` (the badges, after any step or change) and ``go_in_force`` (the
effect, core first) are what the entry points call. They, ``push`` and
``record_effect_error`` are the only code here that commits: they run after
the caller's own local commit.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.catalogue import ProcedureDefinition
from engine.contracts import (
    ADDITION_KINDS,
    REMOVAL_KINDS,
    PluginRegistry,
    RegulatorPlugin,
    plugin_for,
)
from engine.events import BRUSSELS
from engine.filing import context_of_procedure
from engine.lifecycle import ENGINE_ACTOR, move_to_step, take_automatic_edge
from engine.steps import (
    GOES_ON_OVER,
    LEFT_THE_CRM,
    LIVE_STATUSES,
    OPEN,
    PHOTO_DAY,
    announced_as,
    own_day,
    place_of,
    takes_back,
)
from engine.timeline import (
    Move,
    RowState,
    Standing,
    arrival,
    as_day,
    rows_of,
)
from ports.core_effects import CoreEffectsPort, EffectConflictError, EpisodeWrite
from ports.crm_engine import Days, EngineCrmRead, Episode, RowKey
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    ProcedureStatus,
    RegulatoryStatus,
    SubjectType,
)
from shared.models.local_models import (
    ChangeModel,
    DossierModel,
    ModuleActivationModel,
    ProcedureDefinitionModel,
    StatusEventModel,
)

logger = logging.getLogger(__name__)

_METER = int(ChangeSubjectType.METER)
_KEY = int(ChangeSubjectType.KEY)

ADDITIONS = {kind: int(subject) for kind, subject in ADDITION_KINDS.items()}
REMOVALS = {kind: int(subject) for kind, subject in REMOVAL_KINDS.items()}
TRACKED_KINDS = {**ADDITIONS, **REMOVALS}

# A new key moves a row only while it is one of these.
_MOVABLE = frozenset(
    {
        RegulatoryStatus.PENDING_GRD,
        RegulatoryStatus.PENDING_REGULATOR,
        RegulatoryStatus.AUTHORIZED,
        RegulatoryStatus.ACTIVE,
    }
)
# What a row written ACTIVE first is to read next.
_AFTER_ACTIVE = frozenset(
    {RegulatoryStatus.ACTIVE, RegulatoryStatus.LEAVING, RegulatoryStatus.ENDED}
)
_DAY = datetime.timedelta(days=1)


@dataclass(frozen=True)
class StepOverride:
    """Plan a procedure as if it stood on ``step``: what a response would do
    (the dry run), or what going in force writes before it is journaled."""

    step: str
    effective_date: datetime.date | None = None


@dataclass(frozen=True)
class _Procedure:
    id: int
    step: str
    common: ProcedureStatus
    effective_date: datetime.date | None
    definition: ProcedureDefinition
    plugin: RegulatorPlugin
    overridden: bool = False


@dataclass
class _KeyRow:
    """A key's row: its change, and what each key replacing it found there."""

    id_sharing_operation: int
    owner: ChangeModel | None = None
    replaced_by: list[ChangeModel] = field(default_factory=list)


def is_tracked(change: ChangeModel) -> bool:
    """A change whose subject the core tracks: a meter or a key of an operation."""
    return (
        change.kind in TRACKED_KINDS
        and change.subject_type == TRACKED_KINDS[change.kind]
        and change.id_sharing_operation is not None
    )


# -- loading ---------------------------------------------------------------------


async def _changes_of(
    local: AsyncSession, id_community: int, dossier_ids: Iterable[int]
) -> list[ChangeModel]:
    ids = sorted(set(dossier_ids))
    if not ids:
        return []
    rows = await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_dossier.in_(ids),
            ChangeModel.kind.in_(list(TRACKED_KINDS)),
        )
    )
    return [c for c in rows if is_tracked(c)]


async def _changes_on(
    local: AsyncSession, id_community: int, subjects: set[tuple[int, int, str]]
) -> list[ChangeModel]:
    """Every tracked change on these (operation, type, ref) subjects, oldest
    first: the procedures that touched them, wherever they are. A meter's in
    EVERY operation of the community: the core allows it one row per day,
    whichever operation the row is about. Not what a baseline still asks about
    (``engine.photo``): nobody knows what the GRD has of it."""
    if not subjects:
        return []
    meters = {ref for _operation, subject_type, ref in subjects if subject_type == _METER}
    rows = await local.scalars(
        select(ChangeModel)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_ref.in_(sorted({s[2] for s in subjects})),
            ChangeModel.id_sharing_operation.is_not(None),
            ChangeModel.kind.in_(list(TRACKED_KINDS)),
            ChangeModel.status != int(ChangeStatus.PENDING),
        )
        .order_by(ChangeModel.id)
    )
    return [
        c
        for c in rows
        if is_tracked(c)
        and (
            (c.subject_type == _METER and c.subject_ref in meters)
            or (int(c.id_sharing_operation or 0), c.subject_type, c.subject_ref) in subjects
        )
    ]


async def _procedures(
    local: AsyncSession,
    registry: PluginRegistry,
    ids: Iterable[int],
    overrides: Mapping[int, StepOverride],
) -> dict[int, _Procedure]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await local.execute(
        select(DossierModel, ProcedureDefinitionModel.code, ProcedureDefinitionModel.version)
        .join(
            ProcedureDefinitionModel,
            ProcedureDefinitionModel.id == DossierModel.id_procedure_definition,
        )
        .where(DossierModel.id.in_(wanted))
    )
    procedures = {}
    for dossier, code, version in rows.tuples():
        plugin = plugin_for(registry, dossier.regulator)
        entry = plugin.catalogue().get(code, version) if plugin else None
        if plugin is None or entry is None:
            continue
        override = overrides.get(dossier.id)
        step = override.step if override else str(dossier.step)
        procedures[dossier.id] = _Procedure(
            id=dossier.id,
            step=step,
            common=entry.definition.step(step).common_status,
            effective_date=(override.effective_date if override else None)
            or dossier.effective_date,
            definition=entry.definition,
            plugin=plugin,
            overridden=override is not None,
        )
    return procedures


# -- pins ------------------------------------------------------------------------


async def _baseline_origins(local: AsyncSession, changes: Sequence[ChangeModel]) -> dict[int, int]:
    """{period id: its baseline procedure}, for the changes the baseline filed."""
    periods = {
        int(marker["period"])
        for c in changes
        if isinstance(marker := (c.payload_json or {}).get("baseline"), Mapping)
        and marker.get("period") is not None
    }
    if not periods:
        return {}
    rows = await local.execute(
        select(ModuleActivationModel.id, ModuleActivationModel.baseline_json).where(
            ModuleActivationModel.id.in_(sorted(periods))
        )
    )
    return {
        int(period): int(baseline["id_dossier"])
        for period, baseline in rows.tuples()
        if baseline and baseline.get("id_dossier")
    }


def _addition_origin(change: ChangeModel, baseline_origins: Mapping[int, int]) -> int | None:
    marker = (change.payload_json or {}).get("baseline")
    if isinstance(marker, Mapping) and marker.get("period") is not None:
        origin = baseline_origins.get(int(marker["period"]))
        if origin is not None:
            return origin
    return change.id_dossier


def _confirmed_row(change: ChangeModel, baseline_origins: Mapping[int, int]) -> dict[str, Any]:
    """The pin of the row the baseline's confirmation wrote for an entry it
    filed in a draft, before any plan pinned it. Empty for any other entry."""
    if "baseline" not in (change.payload_json or {}):
        return {}
    origin = _addition_origin(change, baseline_origins)
    return {"origin": origin, "no": 1} if origin not in (None, change.id_dossier) else {}


def _prior(episode: Episode) -> dict[str, Any]:
    """The row as a removal found it. A row still leaving (the baseline wrote it
    so for a removal it filed) was active before."""
    state = RowState.of(episode)
    if state.status == RegulatoryStatus.LEAVING:
        state = RowState(RegulatoryStatus.ACTIVE, state.valid_from, None, state.ref)
    return state.pinned()


async def _pins(
    local: AsyncSession,
    crm: EngineCrmRead,
    id_community: int,
    changes: Sequence[ChangeModel],
    procedures: Mapping[int, _Procedure],
    baseline_origins: Mapping[int, int],
    *,
    persist: bool,
) -> dict[int, dict[str, Any]]:
    pins: dict[int, dict[str, Any]] = {}
    by_id = {c.id: c for c in changes}
    for change in _in_turn(changes):
        payload = dict(change.payload_json or {})
        pin = dict(payload.get("episode") or {})
        operation = int(change.id_sharing_operation or 0)
        if change.kind in ADDITIONS:
            after = by_id.get(announced_as(change) or 0)
            if after is not None and after.id_dossier == change.id_dossier:
                pin = pin or pins.pop(change.id, {}) or _confirmed_row(change, baseline_origins)
                if not pin or not (after.payload_json or {}).get("episode"):
                    # The same entry: its row, if it has one, goes on as that one's.
                    if pin:
                        pins[after.id] = pin
                    if persist and "episode" in payload:
                        change.payload_json = {k: v for k, v in payload.items() if k != "episode"}
                    continue
            pin = pin or dict(pins.get(change.id, {}))
            if "origin" not in pin:
                origin = _addition_origin(change, baseline_origins)
                if origin is None:
                    continue  # not filed yet (a baseline awaiting confirmation)
                pin["origin"] = origin
            if "no" not in pin:
                pin["no"] = _stay_number(change, int(pin["origin"]), changes, pins)
            procedure = procedures.get(change.id_dossier or 0)
            if (
                change.kind == "key_changed"
                and "replaces" not in pin
                and procedure is not None
                and procedure.overridden
                and procedure.common == ProcedureStatus.IN_FORCE
            ):
                pin["replaces"] = [
                    {"origin": e.id_dossier_origin, "ref": e.subject_ref, "prior": _prior(e)}
                    for e in await crm.active_keys(id_community, operation)
                    if e.subject_ref != change.subject_ref
                ]
        elif "origin" not in pin:
            found = await _removal_pin(
                crm, id_community, change, changes, pins, baseline_origins, operation=operation
            )
            if found is None:
                continue  # nothing to move, for now; the next plan looks again
            pin = found
        elif "no" not in pin:  # pinned before the stays were numbered
            pin["no"] = _number(pins.get(pin.get("entry") or 0) or {})
        pins[change.id] = pin
        if persist and payload.get("episode") != pin:
            change.payload_json = {**payload, "episode": pin}
    if persist:
        await local.flush()
    return pins


def _number(pin: Mapping[str, Any]) -> int:
    """The stay a pin names; the first when it was pinned before they were
    numbered."""
    return int(pin.get("no") or 1)


def _row(change: ChangeModel, pin: Mapping[str, Any]) -> RowKey:
    return (int(pin["origin"]), change.subject_type, change.subject_ref, _number(pin))


def row_named(payload: Mapping[str, Any], subject_type: int, subject_ref: str) -> RowKey | None:
    """The core's row a change's payload pins."""
    pin = payload.get("episode")
    if not isinstance(pin, Mapping) or pin.get("origin") is None:
        return None
    return (int(pin["origin"]), subject_type, subject_ref, _number(pin))


def pinned_row(change: ChangeModel) -> RowKey | None:
    """The core's row a change owns or moves, once planned."""
    return row_named(change.payload_json or {}, change.subject_type, change.subject_ref)


def _stay_number(
    change: ChangeModel,
    origin: int,
    changes: Sequence[ChangeModel],
    pins: Mapping[int, Mapping[str, Any]],
) -> int:
    """The number of an entry's stay among those of its meter in the procedure
    ``origin``: the next one, for good. That of an entry taken back or excluded
    is never given again, its row says what became of it: only the same entry,
    taken back in its draft and announced again there, moved or not, keeps its
    own (``announced_as``). A key has one row per procedure, and so has an entry
    in force before this engine: the core's row is what it left there."""
    before = change.status == int(ChangeStatus.APPLIED) and _applied_day(change) is None
    if change.subject_type != _METER or before:
        return 1
    taken = [
        int(pin["no"])
        for c in changes
        if c is not change
        and c.kind in ADDITIONS
        and c.subject_type == change.subject_type
        and c.subject_ref == change.subject_ref
        and (pin := pins.get(c.id) or (c.payload_json or {}).get("episode"))
        and pin.get("origin") == origin
        and pin.get("no") is not None
    ]
    return max(taken, default=0) + 1


async def _removal_pin(
    crm: EngineCrmRead,
    id_community: int,
    removal: ChangeModel,
    changes: Sequence[ChangeModel],
    pins: Mapping[int, Mapping[str, Any]],
    baseline_origins: Mapping[int, int],
    *,
    operation: int,
) -> dict[str, Any] | None:
    payload = removal.payload_json or {}
    if payload.get("episode_origin") is not None:  # a removal the baseline listed
        return {
            "origin": int(payload["episode_origin"]),
            "no": int(payload.get("episode_no") or 1),
            "prior": RowState(
                RegulatoryStatus.ACTIVE,
                as_day(payload.get("valid_from")),
                None,
                str(payload["episode_origin"]),
            ).pinned(),
        }
    candidates = [
        c
        for c in reversed(changes)
        if _before(c, removal)
        and c.kind in ADDITIONS
        and c.subject_ref == removal.subject_ref
        and c.id_sharing_operation == removal.id_sharing_operation
        and c.status
        in (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED), int(ChangeStatus.APPLIED))
        and c.id in pins
    ]
    # A removal on the day of an earlier entry takes back THAT entry (a
    # correction takes its steps back on the days it announced them), even
    # when the same correction already took back a later exit.
    day = own_day(removal)
    owner = next((c for c in candidates if day and own_day(c) == day), None) or (
        candidates[0] if candidates else None
    )
    episode = await crm.live_episode(
        id_community,
        id_sharing_operation=operation,
        subject_type=_METER,
        subject_ref=removal.subject_ref,
    )
    if owner is not None:
        origin, _type, _ref, number = _row(owner, pins[owner.id])
        pin: dict[str, Any] = {"origin": origin, "no": number, "entry": owner.id}
        if episode is not None and (episode.id_dossier_origin, episode.episode_no) == (
            origin,
            number,
        ):
            pin["prior"] = _prior(episode)
        return pin
    if episode is None or (episode.id_dossier_origin, episode.episode_no) in _answering(
        removal, changes, baseline_origins
    ):
        return None
    return {
        "origin": episode.id_dossier_origin,
        "no": episode.episode_no,
        "prior": _prior(episode),
    }


def _answering(
    removal: ChangeModel, changes: Sequence[ChangeModel], baseline_origins: Mapping[int, int]
) -> set[tuple[int, int]]:
    """The rows, as (origin, number), of the additions filed after ``removal``: the meter coming
    back, never what the removal found (a removal sent before the core had a
    row for the meter would otherwise take the comeback's, and end it). The
    baseline's records of what it found are not among them: its photo is older
    than any event (``_photo_record``)."""
    return {
        (row[0], row[3]) if (row := pinned_row(c)) is not None else (origin, 1)
        for c in changes
        if c.id != removal.id
        and not _before(c, removal)
        and announced_as(c) is None
        and c.kind in ADDITIONS
        and c.subject_ref == removal.subject_ref
        and c.id_sharing_operation == removal.id_sharing_operation
        and not _photo_record(c, baseline_origins)
        and (origin := _addition_origin(c, baseline_origins)) is not None
    }


def _before(addition: ChangeModel, removal: ChangeModel) -> bool:
    """Was ``addition`` filed before ``removal``? What a photo found is older
    than all that was said since, written after it or not (``steps.place_of``)."""
    found = PHOTO_DAY in (addition.payload_json or {})
    return addition.id < (place_of(removal) if found else removal.id)


def _in_turn(changes: Sequence[ChangeModel]) -> list[ChangeModel]:
    """In the order filed, each removal after the entries it may end."""
    found = [c for c in changes if c.kind in ADDITIONS and PHOTO_DAY in (c.payload_json or {})]

    def turn(change: ChangeModel) -> tuple[int, bool]:
        ends = [
            c.id
            for c in found
            if change.kind not in ADDITIONS
            and (c.id_sharing_operation, c.subject_ref)
            == (change.id_sharing_operation, change.subject_ref)
            and _before(c, change)
        ]
        last = max(ends, default=0)
        return max(last, change.id), last > change.id

    return sorted(changes, key=turn)


def _photo_record(change: ChangeModel, baseline_origins: Mapping[int, int]) -> bool:
    """The baseline's record of a meter its "active" answer found there,
    written APPLIED on the baseline procedure itself at confirmation: the
    photo, older than any event. An addition a "not notified" or "in
    progress" answer files carries the baseline's marker too, but sits in a
    procedure of its own and is a change like any other, applied or not:
    after a removal, it is the meter coming back."""
    marker = (change.payload_json or {}).get("baseline")
    if not isinstance(marker, Mapping) or marker.get("period") is None:
        return False
    origin = baseline_origins.get(int(marker["period"]))
    return origin is not None and change.id_dossier == origin


# -- effect days ----------------------------------------------------------------


def _own_day(change: ChangeModel) -> datetime.date | None:
    """The day the CRM says a meter enters or leaves (``effective_date``)."""
    if change.subject_type != _METER:
        return None
    try:
        return as_day((change.payload_json or {}).get("effective_date"))
    except ValueError:
        return None


def effect_day(change: ChangeModel, effective: datetime.date | None) -> datetime.date | None:
    """The day a meter's change takes effect: its own day (the CRM's), never
    before its procedure's effect date, which the GRD applies nothing before.
    None while that date is not known."""
    if effective is None:
        return None
    own = _own_day(change)
    return max(effective, own) if own is not None else effective


def _applied_day(change: ChangeModel) -> datetime.date | None:
    """The day a change put in force by this engine took effect, as its
    in-force write recorded it (``effect_day``). None for one in force before
    (no mark): its row is what the core holds, never planned again by the
    rule of the own day."""
    try:
        return as_day((change.payload_json or {}).get("effect_day"))
    except ValueError:
        return None


def _reached(day: datetime.date, on: datetime.date, effective: datetime.date | None) -> bool:
    """Has a move in force taken effect by ``on``? One that takes effect with
    its procedure has, even when that goes in force ahead of its date."""
    return day <= (max(on, effective) if effective is not None else on)


# -- a change, its procedure's step -> a move ---------------------------------------


def _standing(
    change: ChangeModel, procedure: _Procedure | None
) -> tuple[Standing, RegulatoryStatus | None]:
    """How far a change has gone, and what an addition's row says while it is
    not in force (None: nothing to say)."""
    status = ChangeStatus(change.status)
    if status == ChangeStatus.APPLIED:
        return Standing.IN_FORCE, None
    if status == ChangeStatus.REFUSED:
        return Standing.NOTHING, RegulatoryStatus.REFUSED
    if status in (ChangeStatus.EXCLUDED, ChangeStatus.CANCELLED):
        return Standing.NOTHING, RegulatoryStatus.WITHDRAWN
    if status == ChangeStatus.DEFERRED:
        return Standing.WAITING, RegulatoryStatus.TO_NOTIFY
    if status != ChangeStatus.ATTACHED or procedure is None:
        return Standing.NOTHING, None
    if procedure.common in (ProcedureStatus.DRAFT, ProcedureStatus.READY):
        return Standing.WAITING, RegulatoryStatus.TO_NOTIFY
    if procedure.common == ProcedureStatus.LAPSED:
        return Standing.NOTHING, RegulatoryStatus.TO_NOTIFY
    if procedure.common == ProcedureStatus.SENT:
        return Standing.SENT, procedure.plugin.episode_status(procedure.definition, procedure.step)
    if procedure.common == ProcedureStatus.IN_FORCE:
        return Standing.IN_FORCE, None
    if procedure.common == ProcedureStatus.REFUSED:
        return Standing.NOTHING, RegulatoryStatus.REFUSED
    if procedure.common == ProcedureStatus.CANCELLED:
        return Standing.NOTHING, RegulatoryStatus.WITHDRAWN
    return Standing.NOTHING, None


#: A move older than any event: the baseline's record of what its photo found,
#: written at its confirmation; a row of the core no change here filed.
_BEFORE_ALL = -(10**15)


@dataclass(frozen=True)
class _Place:
    """Where a change stands: how far it has gone, what its row says while it
    is not in force, and its procedure's effect date."""

    standing: Standing
    shows: RegulatoryStatus | None = None
    effective: datetime.date | None = None
    overridden: bool = False


def _place(change: ChangeModel, procedure: _Procedure | None) -> _Place:
    standing, shows = _standing(change, procedure)
    if procedure is None:
        return _Place(standing, shows)
    return _Place(standing, shows, procedure.effective_date, procedure.overridden)


def _move(
    change: ChangeModel,
    row: RowKey,
    place: _Place,
    baseline_origins: Mapping[int, int],
    *,
    on: datetime.date,
    first: datetime.date | None = None,
) -> Move:
    """``first``: the first day of the row it holds, when it is of before."""
    entering = change.kind in ADDITIONS
    day, reached, history = None, False, False
    if place.standing == Standing.IN_FORCE:
        applied = change.status == int(ChangeStatus.APPLIED)
        day = _applied_day(change) if applied else effect_day(change, place.effective)
        history = day is None or not (applied or place.overridden)
        if history and entering:
            day = first or datetime.date.min
        elif history:
            # What the photo found gone is out since the CRM's day, whatever last
            # day the manager gave its row.
            day = place.effective or as_day(own_day(change))
        reached = history or (day is not None and _reached(day, on, place.effective))
    elif place.standing == Standing.SENT:
        day = effect_day(change, place.effective)
    order = place_of(change)
    if entering and _photo_record(change, baseline_origins):
        order += _BEFORE_ALL
    return Move(
        change=change.id,
        order=order,
        entering=entering,
        row=row,
        standing=place.standing,
        own=_own_day(change),
        day=day,
        reached=reached,
        ref=str(change.id_dossier) if change.id_dossier is not None else None,
        shows=place.shows,
        history=history,
        undoes=takes_back(change),
        gone=_gone(change),
        over=_over(change),
    )


def _over(change: ChangeModel) -> frozenset[datetime.date]:
    days = (change.payload_json or {}).get(GOES_ON_OVER) or ()
    return frozenset(datetime.date.fromisoformat(day) for day in days)


def _first_day(
    held: Episode | None, prior: RowState | None, comebacks: Set[datetime.date]
) -> datetime.date | None:
    """The first day of a row of before this engine: the core's, unless it was
    just written from a comeback's day (``Timeline.waits``) and is to read its
    own again."""
    first = held.valid_from if held is not None else None
    if first is None or first not in comebacks or prior is None:
        return first
    return prior.valid_from if (prior.valid_from or datetime.date.min) < first else first


def _gone(change: ChangeModel) -> bool:
    """A step a later event took back while the GRD did not have it: in its
    draft (cancelled), or once it never would (``steps.LEFT_THE_CRM``)."""
    left = (change.payload_json or {}).get(LEFT_THE_CRM)
    return change.status == int(ChangeStatus.CANCELLED) or left is not None


def _says_nothing(move: Move) -> Move:
    return replace(
        move, standing=Standing.NOTHING, day=None, reached=False, shows=RegulatoryStatus.WITHDRAWN
    )


def _timelines(
    changes: Sequence[ChangeModel],
    pins: Mapping[int, Mapping[str, Any]],
    places: Mapping[int, _Place],
    current: Mapping[RowKey, Episode],
    found: Mapping[RowKey, RowState],
    baseline_origins: Mapping[int, int],
    *,
    on: datetime.date,
) -> dict[int, list[Move]]:
    """One meter's moves, one sequence per operation."""
    by_operation: dict[int, list[Move]] = {}
    comebacks: dict[int, set[datetime.date]] = {}
    for change in changes:
        days = comebacks.setdefault(int(change.id_sharing_operation or 0), set())
        days |= _over(change)
        own = _own_day(change)
        if change.kind in ADDITIONS and own is not None:
            days.add(own)
    for change in changes:
        pin = pins.get(change.id)
        if pin is None and change.kind in ADDITIONS:
            continue  # not filed yet
        # An exit that found no row to move (sent before the core had one)
        # still takes the meter out: it rules, and moves nothing.
        row = (
            _row(change, pin)
            if pin is not None
            else (-change.id, change.subject_type, change.subject_ref, 1)
        )
        operation = int(change.id_sharing_operation or 0)
        first = _first_day(current.get(row), found.get(row), comebacks[operation])
        by_operation.setdefault(operation, []).append(
            _move(change, row, places[change.id], baseline_origins, on=on, first=first)
        )
    for operation, moves in by_operation.items():
        # Two of one place: a step the GRD kept, set after those dated before it
        # (``tidying``), and the last of them.
        moves.sort(key=lambda m: (m.order, m.own or datetime.date.min, m.change))
        moves[:] = [replace(m, order=i) for i, m in enumerate(moves)]
        there = {m.change for m in moves}
        moves[:] = [m if m.undoes in there else replace(m, undoes=None) for m in moves]
        # The take-back of a step the GRD refused, or never had, says nothing.
        gone = {m.change for m in moves if not m.live}
        moves[:] = [_says_nothing(m) if m.undoes in gone else m for m in moves]
        owned = {m.row for m in moves if m.entering}
        for row in {m.row for m in moves if m.row[0] > 0} - owned:
            # A row no change here filed (older than the annexe's records).
            held = current.get(row)
            first = _first_day(held, found.get(row), comebacks[operation])
            moves.append(
                Move(
                    change=0,
                    order=_BEFORE_ALL,
                    entering=True,
                    row=row,
                    standing=Standing.IN_FORCE,
                    day=first or datetime.date.min,
                    reached=True,
                    ref=held.regulatory_ref if held is not None else None,
                    history=True,
                )
            )
    return by_operation


def _found(
    changes: Sequence[ChangeModel], pins: Mapping[int, Mapping[str, Any]]
) -> dict[RowKey, RowState]:
    """What the latest exit filed against each row found there: what a row
    in force before this engine goes back to once no exit moves it any more.
    On a row an entry of ours owns, only an active one counts (an exit filed
    earlier saw a state its in-force write has replaced)."""
    owned = {
        _row(c, pin) for c in changes if c.kind in ADDITIONS and (pin := pins.get(c.id)) is not None
    }
    found: dict[RowKey, RowState] = {}
    for change in changes:
        pin = pins.get(change.id)
        if change.kind not in REMOVALS or pin is None or not pin.get("prior"):
            continue
        key = _row(change, pin)
        state = RowState.from_pin(pin["prior"])
        if key not in owned or state.status == RegulatoryStatus.ACTIVE:
            found[key] = state
    return found


def _written_ahead(held: RowState, ahead: Mapping[RowKey, RowState | None], key: RowKey) -> bool:
    """The core already holds what a signed procedure's in-force write put
    there, its step not taken yet (a crash between the two commits, which the
    next effect run completes): planning it from the step before must not
    undo it. ``ahead``: the rows as if that procedure were in force."""
    if key not in ahead:
        return False
    state = ahead[key]
    if state is None:
        return held.status != RegulatoryStatus.ENDED
    if state == held:
        return True
    return (
        held.status == RegulatoryStatus.ACTIVE
        and state.status in _AFTER_ACTIVE
        and state.valid_from == held.valid_from
    )


# -- keys --------------------------------------------------------------------------


def _key_state(
    row: _KeyRow, held: RowState | None, procedures: Mapping[int, _Procedure]
) -> RowState | None:
    """A key's row: what its own change says, ended by the key replacing it as
    that one takes effect. An applied change is the core's truth."""
    if any(c.status == int(ChangeStatus.APPLIED) for c in row.replaced_by):
        return None
    state = held
    owner = row.owner
    if owner is not None:
        procedure = procedures.get(owner.id_dossier or 0)
        ref = str(owner.id_dossier) if owner.id_dossier is not None else None
        standing, shows = _standing(owner, procedure)
        effective = procedure.effective_date if procedure is not None else None
        if standing == Standing.IN_FORCE:
            overridden = procedure is not None and procedure.overridden
            if owner.status != int(ChangeStatus.APPLIED) and overridden:
                state = RowState(RegulatoryStatus.ACTIVE, effective, None, ref)
        elif shows is None or (shows == RegulatoryStatus.WITHDRAWN and held is None):
            return None
        else:
            signed = effective if shows == RegulatoryStatus.AUTHORIZED else None
            state = RowState(shows, signed, None, ref)
            if (
                signed is not None
                and held is not None
                and held.ref == ref
                and held.valid_from == signed
                and held.status in (RegulatoryStatus.ACTIVE, RegulatoryStatus.ENDED)
            ):
                return None  # written ahead of its step (``_written_ahead``)
    if state is None:
        return None
    for change in row.replaced_by:
        procedure = procedures.get(change.id_dossier or 0)
        if (
            change.status != int(ChangeStatus.ATTACHED)
            or procedure is None
            or not procedure.overridden
            or procedure.common != ProcedureStatus.IN_FORCE
            or procedure.effective_date is None
            or state.status not in _MOVABLE
        ):
            continue
        last = procedure.effective_date - _DAY
        ref = str(change.id_dossier)
        if state.valid_from is not None and last < state.valid_from:
            state = RowState(RegulatoryStatus.WITHDRAWN, state.valid_from, None, ref)
        else:
            state = RowState(RegulatoryStatus.ENDED, state.valid_from, last, ref)
    return state


# -- the plan --------------------------------------------------------------------


def _carries(change: ChangeModel) -> bool:
    return change.status not in (int(ChangeStatus.CANCELLED), int(ChangeStatus.EXCLUDED))


async def plan(
    local: AsyncSession,
    crm: EngineCrmRead,
    registry: PluginRegistry,
    id_community: int,
    dossier_ids: Iterable[int],
    *,
    overrides: Mapping[int, StepOverride] | None = None,
    persist_pins: bool = True,
    on: datetime.date | None = None,
) -> list[EpisodeWrite]:
    """The writes that bring the core in line with these procedures: every
    row a tracked change of theirs owns or moves, folded with every other
    change on the same subjects, minus what the core already holds.

    ``overrides`` plans a procedure on another step (``StepOverride``);
    ``persist_pins=False`` (a dry run) computes the pins without saving them;
    ``on`` is the day planned for (today in Brussels by default): a change in
    force whose own day has not come yet is authorised, or leaving, until it
    does. Flushes, never commits."""
    overrides = overrides or {}
    on = on or datetime.datetime.now(BRUSSELS).date()
    seed = await _changes_of(local, id_community, dossier_ids)
    if not seed:
        return []
    subjects = {(int(c.id_sharing_operation or 0), c.subject_type, c.subject_ref) for c in seed}
    changes = await _changes_on(local, id_community, subjects)
    procedures = await _procedures(
        local, registry, {c.id_dossier for c in changes if c.id_dossier is not None}, overrides
    )
    baseline_origins = await _baseline_origins(local, changes)
    pins = await _pins(
        local, crm, id_community, changes, procedures, baseline_origins, persist=persist_pins
    )

    operations: dict[RowKey, int] = {}
    keys: dict[RowKey, _KeyRow] = {}
    for change in changes:
        pin = pins.get(change.id)
        if pin is None:
            continue
        operation = int(change.id_sharing_operation or 0)
        key = _row(change, pin)
        operations.setdefault(key, operation)
        if change.subject_type != _KEY:
            continue
        row = keys.setdefault(key, _KeyRow(operation))
        # The latest key on the row wins, a live one before one that carries
        # nothing.
        if row.owner is None or _carries(change) or not _carries(row.owner):
            row.owner = change
        for replaced in pin.get("replaces") or ():
            old = (int(replaced["origin"]), _KEY, str(replaced["ref"]), 1)
            operations.setdefault(old, operation)
            keys.setdefault(old, _KeyRow(operation)).replaced_by.append(change)
    if persist_pins:
        _mark_effect_days(changes, procedures)
        await local.flush()
    meters = sorted({c.subject_ref for c in changes if c.subject_type == _METER})
    current = await crm.episode_rows(id_community, list(operations))
    waiting = await crm.waiting_records(id_community, meters)

    def held_by(key: RowKey) -> RowState | None:
        return RowState.of(current[key]) if key in current else None

    states: dict[RowKey, RowState | None] = {
        key: _key_state(row, held_by(key), procedures) for key, row in keys.items()
    }
    for ref in meters:
        about = [c for c in changes if c.subject_type == _METER and c.subject_ref == ref]
        states.update(
            _meter_states(about, pins, procedures, current, waiting, baseline_origins, on=on)
        )
    writes = []
    for key, operation in operations.items():
        state, held = states.get(key), held_by(key)
        if state is None or state == held:
            continue
        origin, subject_type, subject_ref, number = key
        if (
            (operation, subject_type, subject_ref) not in subjects
            and state.status in _MOVABLE
            and (held is None or not (held.tracked or held.aside))
        ):
            # The meter's row in an operation not planned here: it makes way
            # when it has to and comes back once it can, its own procedure's
            # sync brings it in.
            continue
        writes.append(
            EpisodeWrite(
                id_sharing_operation=operation,
                subject_type=subject_type,
                subject_ref=subject_ref,
                id_dossier_origin=origin,
                regulatory_status=state.status,
                valid_from=state.valid_from,
                valid_to=state.valid_to,
                regulatory_ref=state.ref,
                episode_no=number,
            )
        )
    return writes


def _meter_states(
    changes: Sequence[ChangeModel],
    pins: Mapping[int, Mapping[str, Any]],
    procedures: Mapping[int, _Procedure],
    current: Mapping[RowKey, Episode],
    waiting: Mapping[tuple[int, str], Sequence[Days]],
    baseline_origins: Mapping[int, int],
    *,
    on: datetime.date,
) -> dict[RowKey, RowState | None]:
    """One meter's rows, over all its operations (``engine.timeline``)."""
    found = _found(changes, pins)

    def rows(
        as_in_force: int | None = None, core: Mapping[RowKey, Episode] = current
    ) -> dict[RowKey, RowState | None]:
        planned = dict(procedures)
        if as_in_force is not None:
            planned[as_in_force] = dataclasses.replace(
                procedures[as_in_force], common=ProcedureStatus.IN_FORCE, overridden=True
            )
        places = {c.id: _place(c, planned.get(c.id_dossier or 0)) for c in changes}
        timelines = _timelines(changes, pins, places, core, found, baseline_origins, on=on)
        records = [waiting.get((operation, changes[0].subject_ref), ()) for operation in timelines]
        return rows_of(list(timelines.values()), core, found, on=on, waiting=records)

    states = rows()
    signed = [
        p.id
        for p in procedures.values()
        if p.common == ProcedureStatus.SENT and p.effective_date is not None
    ]
    for key, state in states.items():
        held = RowState.of(current[key]) if key in current else None
        if held is None or state is None or state == held:
            continue
        if held.status == RegulatoryStatus.AUTHORIZED:
            continue  # authorised again by its in-force write: nothing lost
        # The row an in-force write moves points at that procedure; one it ends
        # may keep its own (``engine.timeline._ref``).
        core = current
        if held.status == RegulatoryStatus.ENDED:
            # An ended row keeps its days: read as it was the moment before.
            before = int(RegulatoryStatus.LEAVING)
            core = {**current, key: dataclasses.replace(current[key], regulatory_status=before)}
        by = [i for i in signed if held.ref == str(i) or core is not current]
        if any(_written_ahead(held, rows(i, core), key) for i in by):
            states[key] = None
    return states


def _mark_effect_days(changes: Sequence[ChangeModel], procedures: Mapping[int, _Procedure]) -> None:
    """The in-force write of a procedure records, on each meter change it puts
    in force, the day it takes effect (``effect_day``), and on one whose day
    comes after the procedure's effect date, ``late_effect``: the daily job
    re-plans its procedure until that day is written (``settle_late``). Only
    changes so marked are planned by their own day once applied: a procedure
    in force before this engine keeps the rows the core holds."""
    for change in changes:
        procedure = procedures.get(change.id_dossier or 0)
        if (
            procedure is None
            or not procedure.overridden
            or procedure.common != ProcedureStatus.IN_FORCE
            or change.status != int(ChangeStatus.ATTACHED)
            or change.subject_type != _METER
            or change.kind not in TRACKED_KINDS
        ):
            continue
        day = effect_day(change, procedure.effective_date)
        if day is None or procedure.effective_date is None:
            continue
        payload = {
            k: v
            for k, v in (change.payload_json or {}).items()
            if k not in ("effect_day", "late_effect", "late_written")
        }
        payload["effect_day"] = day.isoformat()
        if day > procedure.effective_date:
            payload["late_effect"] = day.isoformat()
        if payload != change.payload_json:
            change.payload_json = payload


async def settle_late(
    local: AsyncSession,
    id_community: int,
    dossier_ids: Iterable[int],
    *,
    on: datetime.date,
    refused: Iterable[str] = (),
) -> list[tuple[int, str]]:
    """After the core took a plan for ``on``: the applied changes of these
    procedures whose own day (``late_effect``) has come are written in their
    final state; mark them ``late_written`` (the daily job then leaves their
    procedure alone). Not those of the meters it ``refused``. Returns them as
    plain (id, kind): the caller commits next. Flushes, never commits."""
    ids = sorted(set(dossier_ids))
    if not ids:
        return []
    rows = await local.execute(
        select(ChangeModel, DossierModel.effective_date)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            DossierModel.id_community == id_community,
            ChangeModel.id_dossier.in_(ids),
            ChangeModel.status == int(ChangeStatus.APPLIED),
            ChangeModel.subject_ref.not_in(sorted(refused)),
            ChangeModel.payload_json.op("?")("late_effect"),
            ~ChangeModel.payload_json.op("?")("late_written"),
        )
    )
    settled = []
    for change, effective in rows.tuples():
        try:
            day = as_day((change.payload_json or {}).get("late_effect"))
        except ValueError:
            continue
        if day is not None and max(on, effective or on) >= day:
            change.payload_json = {**(change.payload_json or {}), "late_written": on.isoformat()}
            settled.append((int(change.id), str(change.kind)))
    await local.flush()
    return settled


async def untold_late_entries(local: AsyncSession, id_community: int) -> list[int]:
    """Entries dated after their procedure's effect date, written in their
    final state (``late_written``, by whichever sync), whose member has not
    been told yet (``late_told``): the daily job tells them."""
    ids = await local.scalars(
        select(ChangeModel.id).where(
            ChangeModel.id_community == id_community,
            ChangeModel.kind == "meter_added",
            ChangeModel.status == int(ChangeStatus.APPLIED),
            ChangeModel.payload_json.op("?")("late_written"),
            ~ChangeModel.payload_json.op("?")("late_told"),
        )
    )
    return sorted(int(i) for i in ids)


async def arrivals(
    local: AsyncSession, crm: EngineCrmRead, id_community: int, change_ids: Iterable[int]
) -> dict[int, datetime.date]:
    """Of these meter entries in force, those that bring their meter into its
    operation, each with the day it does (``engine.timeline.arrival``): not one
    that takes back an exit (unless the entry it restores never brought the
    meter in), nor one another move rules over, nor one whose meter was
    already there the day before (its first day corrected), nor one
    whose arrival the member was told of by the entry it replaces on that very
    day (``told_active``). Nor, yet, the new day of an entry the baseline still
    asks about: the answer says whether the meter was there before
    (``engine.photo.settle``). What a member is told, once per arrival. Reads
    only."""
    ids = sorted(set(change_ids))
    if not ids:
        return {}
    asked = list(
        await local.scalars(
            select(ChangeModel).where(
                ChangeModel.id_community == id_community, ChangeModel.id.in_(ids)
            )
        )
    )
    changes = [
        c
        for c in await _changes_on(
            local, id_community, {(0, c.subject_type, c.subject_ref) for c in asked}
        )
        if c.subject_type == _METER
    ]
    effective = {
        int(i): day
        for i, day in (
            await local.execute(
                select(DossierModel.id, DossierModel.effective_date).where(
                    DossierModel.id_community == id_community,
                    DossierModel.id.in_(sorted({c.id_dossier for c in changes if c.id_dossier})),
                )
            )
        ).tuples()
    }
    held = {c.id: row for c in changes if (row := pinned_row(c)) is not None}
    pins = {c.id: (c.payload_json or {})["episode"] for c in changes if c.id in held}
    origins = await _baseline_origins(local, changes)
    current = await crm.episode_rows(id_community, sorted(set(held.values())))
    # The others stay among the moves: a row whose entry is missing is read as
    # a stay older than the annexe's records.
    places = {
        c.id: _Place(
            Standing.IN_FORCE if c.status == int(ChangeStatus.APPLIED) else Standing.NOTHING,
            None,
            effective.get(c.id_dossier or 0),
        )
        for c in changes
    }
    found = {}
    backs = {c.id: undone for c in changes if (undone := takes_back(c)) is not None}
    waiting = set(
        await local.scalars(
            select(ChangeModel.id).where(
                ChangeModel.id_community == id_community,
                ChangeModel.id.in_(sorted(set(backs.values()))),
                ChangeModel.status == int(ChangeStatus.PENDING),
            )
        )
    )
    for change in asked:
        if backs.get((change.payload_json or {}).get("corrects") or 0) in waiting:
            continue
        about = [
            c
            for c in changes
            if c.subject_ref == change.subject_ref
            and c.id_sharing_operation == change.id_sharing_operation
        ]
        timelines = _timelines(
            about, pins, places, current, _found(about, pins), origins, on=datetime.date.max
        )
        for moves in timelines.values():
            day = arrival(moves, change.id)
            told = {(c.payload_json or {}).get(_TOLD) for c in about if c.id != change.id}
            if day is not None and day.isoformat() not in told:
                found[change.id] = day
    return found


#: On an entry its member was told of: the first day they were told.
_TOLD = "told_active"


async def mark_arrivals_told(
    local: AsyncSession, id_community: int, told: Mapping[int, datetime.date]
) -> None:
    """Flushes, never commits."""
    for change in await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == id_community, ChangeModel.id.in_(sorted(told))
        )
    ):
        change.payload_json = {**(change.payload_json or {}), _TOLD: told[change.id].isoformat()}
    await local.flush()


async def mark_told(
    local: AsyncSession, id_community: int, change_ids: Iterable[int], *, on: datetime.date
) -> None:
    """Flushes, never commits."""
    for change in await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == id_community, ChangeModel.id.in_(sorted(change_ids))
        )
    ):
        change.payload_json = {**(change.payload_json or {}), "late_told": on.isoformat()}
    await local.flush()


#: How long the daily job plans a finished procedure again.
_RECENTLY = datetime.timedelta(days=3)


async def tracked_dossiers(local: AsyncSession, id_community: int) -> list[int]:
    """The procedures holding a tracked change that may still move: what the
    daily reconciliation re-plans. A finished procedure's rows were written
    when it finished; one still carrying an error is retried; one in force
    with a meter change whose own day comes after its effect date is re-planned
    until the core took that change's final state, its day come
    (``late_written``, set by ``settle_late`` after the core's commit): a day
    the job did not run is caught up the next, and planning again writes
    writes nothing. Only the in-force writes of this engine mark
    ``late_effect``.

    One cancelled, refused or lapsed in the last days is planned again too: a
    worker that died after the commit that finished it left its badges behind,
    and nothing else names it. So is one that keeps the day of a comeback the
    stay goes on over (``GOES_ON_OVER``), for the same reason."""
    late = await local.scalars(
        select(ChangeModel.id_dossier)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            DossierModel.id_community == id_community,
            ChangeModel.status == int(ChangeStatus.APPLIED),
            DossierModel.status == int(ProcedureStatus.IN_FORCE),
            ChangeModel.payload_json.op("?")("late_effect"),
            ~ChangeModel.payload_json.op("?")("late_written"),
        )
        .distinct()
    )
    pending = {int(d) for d in late if d is not None}
    rows = await local.execute(
        select(ChangeModel.id_dossier)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.kind.in_(list(TRACKED_KINDS)),
            ChangeModel.id_sharing_operation.is_not(None),
            (
                DossierModel.status.in_(
                    [
                        int(ProcedureStatus.DRAFT),
                        int(ProcedureStatus.READY),
                        int(ProcedureStatus.SENT),
                    ]
                )
            )
            # An error cleared is JSON null, not SQL NULL: the key decides.
            | DossierModel.effect_error_json.op("?")("kind")
            | ChangeModel.payload_json.op("?")(GOES_ON_OVER)
            | (
                DossierModel.status.in_(
                    [
                        int(ProcedureStatus.CANCELLED),
                        int(ProcedureStatus.REFUSED),
                        int(ProcedureStatus.LAPSED),
                    ]
                )
                & (DossierModel.updated_at >= func.now() - _RECENTLY)
            ),
        )
        .distinct()
    )
    return sorted({int(d) for d in rows.scalars() if d is not None} | pending)


# -- after the local commit ------------------------------------------------------


def error_of(kind: str, exc: Exception, *, at: datetime.datetime) -> dict[str, Any]:
    """``dossier.effect_error_json``: why the core refused, for the detail."""
    if isinstance(exc, EffectConflictError):
        return {"kind": kind, "code": "exclude", "subjects": exc.subjects, "at": at.isoformat()}
    return {"kind": kind, "code": "unavailable", "subjects": [], "at": at.isoformat()}


async def push(
    crm_session: AsyncSession,
    effects: CoreEffectsPort,
    id_community: int,
    writes: Sequence[EpisodeWrite],
    *,
    audit_payload: dict[str, Any],
) -> int:
    """Apply the writes in the core and commit it. Run after the local commit
    that saved the pins; on any failure the core is rolled back and the error
    raised, for ``record_effect_error``. A rejected write leaves the row as it
    was: the next plan computes the same writes and tries again."""
    if not writes:
        return 0
    try:
        written = await effects.apply(id_community, writes, audit_payload=audit_payload)
        await crm_session.commit()
    except Exception:
        await crm_session.rollback()
        raise
    return written


async def record_effect_error(
    local: AsyncSession, dossier_ids: Iterable[int], error: dict[str, Any] | None, *, kind: str
) -> None:
    """Set (or, with ``error=None``, clear) the procedures' effect error of this
    ``kind`` ("sync" for the badges, "in_force" for the effect date), in a
    transaction of its own: plain values, no ORM state read across the commit.
    An error of the other kind is left alone."""
    ids = sorted(set(dossier_ids))
    if not ids:
        return
    for dossier in await local.scalars(select(DossierModel).where(DossierModel.id.in_(ids))):
        held = dossier.effect_error_json
        if error is None:
            if held and held.get("kind") == kind:
                dossier.effect_error_json = None
        elif not held or held.get("kind") == kind or kind == "in_force":
            dossier.effect_error_json = error
    await local.commit()


async def sync(
    local: AsyncSession,
    crm_session: AsyncSession,
    crm_read: EngineCrmRead,
    effects: CoreEffectsPort,
    registry: PluginRegistry,
    id_community: int,
    dossier_ids: Iterable[int],
    *,
    now: datetime.datetime,
) -> bool:
    """Bring the core's badges in line with these procedures, AFTER the
    caller's local commit: plan (the pins committed locally), then the core,
    then the late changes whose day the core now holds marked
    (``settle_late``). What the CRM shows is a
    consequence, never a precondition, so this never raises: a failure is kept
    on the procedures (``effect_error_json``, kind "sync") and the daily
    reconciliation tries again. Returns whether the core holds the plan.

    A meter written ACTIVE first (``engine.timeline``) is planned again right
    away, so the core never waits for the next run to hold the last word. A
    meter the core refuses (one EAN in two operations) keeps its own badge
    from moving, not those of the other meters of the procedure."""
    ids = sorted(set(dossier_ids))
    if not ids:
        return True
    on = now.astimezone(BRUSSELS).date()
    refused: EffectConflictError | None = None
    blocked: set[str] = set()
    try:
        for _ in range(_PASSES):
            planned = await plan(local, crm_read, registry, id_community, ids, on=on)
            writes = [
                w for w in planned if w.subject_type != _METER or w.subject_ref not in blocked
            ]
            await local.commit()
            try:
                await push(
                    crm_session,
                    effects,
                    id_community,
                    writes,
                    audit_payload={"reason": "sync", "dossiers": ids},
                )
            except EffectConflictError as exc:
                named = {w.subject_ref for w in writes} & set(exc.subjects)
                if not named:
                    raise
                refused, blocked = exc, blocked | named
                continue
            if not _activates(writes):
                break
        await settle_late(local, id_community, ids, on=on, refused=blocked)
        await local.commit()
    except Exception as exc:
        if not isinstance(exc, EffectConflictError):
            logger.exception("episodes of procedures %s not synced", ids)
        await local.rollback()
        await _keep_error(local, ids, error_of("sync", exc, at=now), kind="sync")
        return False
    if refused is not None:
        error = error_of("sync", EffectConflictError(sorted(blocked)), at=now)
        await _keep_error(local, ids, error, kind="sync")
        return False
    await _keep_error(local, ids, None, kind="sync")
    return True


#: A plan, the same without the meters the core refused, and one more after each
#: ACTIVE write: one for the stay, one for each comeback it goes on over
#: (``engine.timeline.Timeline.waits``). A bound, not a number to reach.
_PASSES = 12


def _activates(writes: Sequence[EpisodeWrite]) -> bool:
    return any(w.regulatory_status == RegulatoryStatus.ACTIVE for w in writes)


async def _keep_error(
    local: AsyncSession, ids: Sequence[int], error: dict[str, Any] | None, *, kind: str
) -> None:
    try:
        await record_effect_error(local, ids, error, kind=kind)
    except Exception:
        logger.exception("effect error of procedures %s not recorded", ids)
        await local.rollback()


# A meter episode the end of its operation takes out: there, or on its way in.
_HELD = [
    int(RegulatoryStatus.PENDING_GRD),
    int(RegulatoryStatus.PENDING_REGULATOR),
    int(RegulatoryStatus.AUTHORIZED),
    int(RegulatoryStatus.ACTIVE),
    int(RegulatoryStatus.LEAVING),
]


async def _end_operation(
    local: AsyncSession,
    crm: EngineCrmRead,
    plugin: RegulatorPlugin,
    dossier: DossierModel,
    *,
    code: str,
    effective_date: datetime.date,
) -> tuple[list[EpisodeWrite], list[int]]:
    """What ending the operation adds before its plan: the open drafts
    cancelled, a removal of each meter it still holds filed into this
    procedure (one already being removed keeps its own). Returns the writes
    ending its active key, which no change carries, and the drafts cancelled
    (to plan with it: their additions are withdrawn).

    A change deferred on one of those drafts is excluded with it: nothing will
    notify it for an operation that ends, and a deferred removal no longer
    counts as the meter already leaving, so the end removes that meter on its
    day like the others."""
    operation = int(dossier.id_sharing_operation or 0)
    community = dossier.id_community
    now = datetime.datetime.now(datetime.UTC)
    drafts = list(
        await local.scalars(
            select(DossierModel).where(
                DossierModel.id_community == community,
                DossierModel.id_sharing_operation == operation,
                DossierModel.status.in_(OPEN),
                DossierModel.id != dossier.id,
            )
        )
    )
    for draft in drafts:
        for deferred in await local.scalars(
            select(ChangeModel).where(
                ChangeModel.id_community == community,
                ChangeModel.id_dossier == draft.id,
                ChangeModel.status == int(ChangeStatus.DEFERRED),
            )
        ):
            deferred.status = int(ChangeStatus.EXCLUDED)
            deferred.payload_json = {
                **(deferred.payload_json or {}),
                "excluded": {
                    "reason": "operation_ended",
                    "procedure": dossier.id,
                    "by": ENGINE_ACTOR,
                    "at": now.isoformat(),
                },
            }
        await local.flush()
        draft_ctx = await context_of_procedure(local, plugin, draft)
        reason = {"reason": "operation_ended", "procedure": dossier.id}
        if draft.status == int(ProcedureStatus.READY):
            await take_automatic_edge(
                local, draft_ctx, draft, ProcedureStatus.DRAFT, day=effective_date, context=reason
            )
        if not await take_automatic_edge(
            local, draft_ctx, draft, ProcedureStatus.CANCELLED, day=effective_date, context=reason
        ):
            logger.warning("procedure %s stays open: no automatic way to cancelled", draft.id)

    leaving = set(
        await local.scalars(
            select(ChangeModel.subject_ref)
            .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
            .where(
                ChangeModel.id_community == community,
                ChangeModel.id_sharing_operation == operation,
                ChangeModel.subject_type == _METER,
                ChangeModel.kind.in_(list(REMOVALS)),
                (
                    (
                        (ChangeModel.status == int(ChangeStatus.DEFERRED))
                        & DossierModel.status.in_(OPEN)
                    )
                    | (
                        (ChangeModel.status == int(ChangeStatus.ATTACHED))
                        & (
                            DossierModel.status.in_(LIVE_STATUSES)
                            | (ChangeModel.id_dossier == dossier.id)
                        )
                    )
                ),
            )
        )
    )
    for episode in await crm.episodes(community, statuses=_HELD):
        if (
            episode.id_sharing_operation != operation
            or episode.subject_type != _METER
            or episode.subject_ref in leaving
        ):
            continue
        leaving.add(episode.subject_ref)
        local.add(
            ChangeModel(
                id_community=community,
                id_sharing_operation=operation,
                kind="meter_removed",
                subject_type=_METER,
                subject_ref=episode.subject_ref,
                payload_json={"ean": episode.subject_ref, "reason": "operation_ended"},
                source_event_id=None,
                procedure_code=code,
                status=int(ChangeStatus.ATTACHED),
                id_dossier=dossier.id,
                detected_at=now,
            )
        )
    await local.flush()

    last_day = effective_date - _DAY
    writes = []
    for key in await crm.active_keys(community, operation):
        ends_before = key.valid_from is not None and last_day < key.valid_from
        writes.append(
            EpisodeWrite(
                id_sharing_operation=operation,
                subject_type=_KEY,
                subject_ref=key.subject_ref,
                id_dossier_origin=key.id_dossier_origin,
                regulatory_status=RegulatoryStatus.WITHDRAWN
                if ends_before
                else RegulatoryStatus.ENDED,
                valid_from=key.valid_from,
                valid_to=None if ends_before else last_day,
                regulatory_ref=str(dossier.id),
            )
        )
    # The drafts an earlier attempt of this end cancelled (the core refused, or
    # was down, after the local commit) are planned with it all the same.
    earlier = await local.scalars(
        select(StatusEventModel.subject_id).where(
            StatusEventModel.id_community == community,
            StatusEventModel.subject_type == int(SubjectType.DOSSIER),
            StatusEventModel.context_json["reason"].astext == "operation_ended",
            StatusEventModel.context_json["procedure"].astext == str(dossier.id),
        )
    )
    return writes, sorted({d.id for d in drafts} | {int(i) for i in earlier})


class InForceError(Exception):
    """The procedure cannot go in force from where it stands."""


async def go_in_force(
    local: AsyncSession,
    crm_session: AsyncSession,
    crm_read: EngineCrmRead,
    effects: CoreEffectsPort,
    registry: PluginRegistry,
    dossier_id: int,
    *,
    effective_date: datetime.date,
    now: datetime.datetime,
    to_step: str | None = None,
    actor: str = ENGINE_ACTOR,
    context: dict[str, Any] | None = None,
) -> list[str]:
    """Put a procedure in force on ``effective_date``, in the order of spec
    « Écriture des effets »: the core first, then the step.

    1. Locally: the pins (the previous key included), committed.
    2. The core: the rows as if in force, and their audit row, committed.
    3. Locally: the step (``to_step``, or the catalogue's automatic edge),
       which settles the changes as applied and meets the effect deadline;
       the effect date; the effect error cleared. Committed.

    A replay after a crash finds 1 and 2 already done (the plan is empty) and
    completes 3. Returns the EANs the core refused (one operation per date),
    in which case the procedure stays where it is with the reason in
    ``effect_error_json``; an empty list when it is in force."""
    dossier = await local.get(DossierModel, dossier_id)
    plugin = plugin_for(registry, dossier.regulator) if dossier is not None else None
    if dossier is None or plugin is None:
        raise InForceError(f"procedure {dossier_id} has no plugin")
    ctx = await context_of_procedure(local, plugin, dossier)
    target = to_step
    if target is None:
        edge = ctx.definition.automatic_edge_to(
            str(dossier.step), ProcedureStatus.IN_FORCE, dossier.variant
        )
        target = edge.target if edge is not None else None
    if (
        target is None
        or ctx.definition.step(target).common_status != ProcedureStatus.IN_FORCE
        or not ctx.definition.allows(str(dossier.step), target, dossier.variant)
    ):
        raise InForceError(f"procedure {dossier_id} cannot go in force from {dossier.step}")
    id_community = dossier.id_community

    ended: list[EpisodeWrite] = []
    cancelled: list[int] = []
    if ctx.definition.ends_operation and dossier.id_sharing_operation is not None:
        ended, cancelled = await _end_operation(
            local,
            crm_read,
            plugin,
            dossier,
            code=ctx.definition.code,
            effective_date=effective_date,
        )
    writes = await plan(
        local,
        crm_read,
        registry,
        id_community,
        [dossier_id, *cancelled],
        overrides={dossier_id: StepOverride(target, effective_date)},
        on=now.astimezone(BRUSSELS).date(),
    )
    writes += ended
    await local.commit()
    try:
        await push(
            crm_session,
            effects,
            id_community,
            writes,
            audit_payload={
                "reason": "in_force",
                "dossier": dossier_id,
                "effective_date": effective_date.isoformat(),
            },
        )
    except EffectConflictError as exc:
        await _keep_error(local, [dossier_id], error_of("in_force", exc, at=now), kind="in_force")
        return exc.subjects

    dossier = await local.get(DossierModel, dossier_id)
    if dossier is None:
        raise InForceError(f"procedure {dossier_id} is gone")
    await local.refresh(dossier)
    ctx = await context_of_procedure(local, plugin, dossier)
    await move_to_step(
        local,
        ctx,
        dossier,
        target,
        day=effective_date,
        actor=actor,
        context={**(context or {}), "effective_date": effective_date.isoformat()},
        effects_written=True,
    )
    dossier.effective_date = effective_date
    dossier.effect_error_json = None
    # Gone in force after a late change's own day (a day the job did not run):
    # the core already holds its final state.
    await settle_late(local, id_community, [dossier_id], on=now.astimezone(BRUSSELS).date())
    await local.commit()
    if _activates(writes):
        # A meter written ACTIVE before it reads leaving: planned again now.
        await sync(
            local, crm_session, crm_read, effects, registry, id_community, [dossier_id], now=now
        )
    return []
