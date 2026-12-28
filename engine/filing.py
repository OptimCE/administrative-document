"""Filing one change into one procedure: the part of the routing that the
baseline confirmation shares (steps 5 and 6 of ``engine.routing``).

- If the change's inverse still sits in an open draft, deferred or not, and the
  change takes back that same move (added then removed before sending), both
  are cancelled, and a system draft left with nothing is cancelled too. A
  meter's change takes back its inverse when both are dated the same day, or
  when the meter itself was deleted (``_undoes``); a move on another date is
  filed beside it.
- Otherwise the change joins the open draft of its family, created if there is
  none; a READY draft goes back to draft and its generated pieces go stale.
- The draft is then recomputed: the plugin's variant (a converted July draft
  keeps its own), the reference GRD, the pieces, the next action.

Where a change goes (``placements``): each procedure handling it; one per
operation for an operation procedure fed by a community change (a new
representative is notified for every operation); and for an operation, an
absorbing procedure's open draft instead of the operation procedures (a new
operation's first meters go into its authorisation request).
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlalchemy import Case, ColumnElement, and_, case, exists, false, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from domain.regions import region_for_regulator
from engine.catalogue import Catalogue, CatalogueEntry, ProcedureDefinition
from engine.contracts import (
    ChangeFact,
    PluginRegistry,
    ProcedureFacts,
    RegulatorPlugin,
    plugin_for,
)
from engine.events import BRUSSELS, INVERSE, UNDO_ONLY, DetectedChange
from engine.lifecycle import (
    ENGINE_ACTOR,
    LifecycleError,
    ProcedureContext,
    cancel_if_emptied,
    context_for,
    mark_generated_stale,
    open_procedure,
    refresh_next_action,
    supply_piece,
    sync_pieces,
    take_automatic_edge,
)
from engine.steps import (
    ANNOUNCED_FOR,
    ENDS,
    LEFT_THE_CRM,
    METER_ADDITIONS,
    OPEN,
    PHOTO_DAY,
    Step,
    correction_of,
    more_to_come,
    on_day,
    steps_of,
    waits_for,
)
from engine.steps import own_day as _own_date
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    DocumentKind,
    OpenedBy,
    ProcedureDocumentStatus,
    ProcedureScope,
    ProcedureStatus,
)
from shared.models.local_models import (
    ChangeModel,
    DocumentModel,
    DossierModel,
    ProcedureDefinitionModel,
)

logger = logging.getLogger(__name__)

RegionOf = Callable[[str], int | None]


async def placements(
    local: AsyncSession,
    catalogue: Catalogue,
    change: DetectedChange,
    *,
    id_community: int,
    day: datetime.date,
    operations: Sequence[int] = (),
    paired: bool = True,
) -> list[tuple[CatalogueEntry, DetectedChange]]:
    """The procedures a change is filed into, each with the change as it is
    filed there. ``operations`` are the community's operations a community
    change concerns (those holding meters): an operation procedure takes one
    such change per operation. Not ``paired``: as if nothing waited about the
    meter."""
    handlers = catalogue.handling(change.kind, day)
    absorbers = catalogue.absorbing(change.kind, day)
    placed = [
        (e, change) for e in handlers if e.definition.procedure_scope == ProcedureScope.COMMUNITY
    ]
    per_operation = [
        e for e in handlers if e.definition.procedure_scope == ProcedureScope.OPERATION
    ]
    if not per_operation and not absorbers:
        return placed
    if change.id_sharing_operation is not None:
        filed = [(change.id_sharing_operation, change)]
    else:
        filed = [
            (operation, dataclasses.replace(change, id_sharing_operation=operation))
            for operation in dict.fromkeys(operations)
        ]
    for operation, operation_change in filed:
        beside = (
            await _paired(local, catalogue, id_community, operation, operation_change)
            if paired
            else None
        )
        if beside is not None:
            placed.append((beside, operation_change))
            continue
        absorber = None
        for entry in absorbers:
            if await _open_draft(local, id_community, operation, entry.definition.family, None):
                absorber = entry
                break
        if absorber is not None:
            placed.append((absorber, operation_change))
        else:
            placed.extend((e, operation_change) for e in per_operation)
    return placed


async def _paired(
    local: AsyncSession,
    catalogue: Catalogue,
    id_community: int,
    operation: int,
    change: DetectedChange,
) -> CatalogueEntry | None:
    """The procedure holding the move a meter's change answers: when the last
    change still filed about the meter in this operation is its inverse, in an
    open draft, the change goes to that draft, whichever procedure it is (an
    authorisation request that absorbs meter changes, or a modification). There
    it takes the move back (``_undoes``) or is notified with it: two drafts
    never tell the GRD contradictory things about one meter, and a comeback is
    never notified without the exit it answers. The step of its own day waiting
    in an open draft comes first, whatever was filed since: that is the one it
    takes back (``_first_undone``). None: the usual placement."""
    inverse_kind = INVERSE.get(change.kind)
    if inverse_kind is None or change.subject_type != ChangeSubjectType.METER:
        return None
    waits = and_(ChangeModel.kind == inverse_kind, DossierModel.status.in_(OPEN))
    last = (
        await local.execute(
            select(
                ChangeModel.kind,
                DossierModel.status,
                ProcedureDefinitionModel.code,
                ProcedureDefinitionModel.version,
            )
            .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
            .join(
                ProcedureDefinitionModel,
                ProcedureDefinitionModel.id == DossierModel.id_procedure_definition,
            )
            .where(
                ChangeModel.id_community == id_community,
                ChangeModel.id_sharing_operation == operation,
                ChangeModel.subject_type == int(change.subject_type),
                ChangeModel.subject_ref == change.subject_ref,
                ChangeModel.kind.in_((change.kind, inverse_kind)),
                ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
                DossierModel.id_community == id_community,
            )
            .order_by(_first_undone(change, waits), ChangeModel.id.desc())
            .limit(1)
        )
    ).first()
    if last is None or last[0] != inverse_kind or last[1] not in OPEN:
        return None
    entry = catalogue.get(last[2], last[3])
    if entry is None or change.kind not in (
        *entry.definition.handles_change_kinds,
        *entry.definition.absorbs_change_kinds,
    ):
        return None
    return entry


def _first_undone(change: DetectedChange, waits: ColumnElement[bool]) -> Case[int]:
    """Of the inverses that wait, those of the day of ``change`` first, and of
    these the meter's own step before the take-back of another one, whichever
    was filed last: the entry of that day deleted, then the meter leaving on
    it, it is the exit that is undone."""
    day = _day_of(change)
    if not day:
        return case((false(), 0), else_=2)
    that_day = and_(waits, on_day(day))
    own = not_(ChangeModel.payload_json.op("?")("takes_back"))
    return case((and_(that_day, own), 0), (that_day, 1), else_=2)


async def file_change(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    entry: CatalogueEntry,
    change: DetectedChange,
    *,
    id_community: int,
    day: datetime.date,
    at: datetime.datetime,
    source_event_id: uuid.UUID | None,
    region_of: RegionOf = region_for_regulator,
    context: dict[str, Any] | None = None,
    notes: list[FilingNote] | None = None,
    follows: bool = False,
) -> tuple[int, int] | None:
    """File one change into one target procedure (steps 5 and 6 above).
    Returns (procedure id, change id), or None when the target cannot take it.
    Shared by the router and the baseline confirmation. What is to be audited
    after the caller's commit is appended to ``notes``. ``follows``: a later
    step filed again after another one: a move of its own, which takes back
    nothing (that one may have no day to tell them apart)."""
    definition = entry.definition
    if (
        definition.procedure_scope == ProcedureScope.OPERATION
        and change.id_sharing_operation is None
    ):
        # ``placements`` gives a community change one operation per filing.
        logger.warning(
            "%s %s is per operation; community change %s not filed there",
            plugin.code,
            definition.code,
            source_event_id,
        )
        return None
    operation = _operation_of(definition, change)

    correction = correction_of(change.payload)
    # A step one correction took back and announces again unchanged (the later
    # steps crm-backend re-sends when it moves an earlier one) cancels its
    # take-back, wherever that sits in the draft: nothing new for the GRD.
    twin = await _twin_take_back(
        local, id_community, operation, change, definition.code, correction
    )
    inverse = twin or await _open_inverse(local, id_community, operation, change, definition.code)
    undone = inverse is not None and not follows and (twin is not None or _undoes(change, inverse))
    if inverse is not None and not undone and not follows and not _own_date(inverse):
        others = await steps_of(local, id_community, operation, change.subject_ref)
        undone = _takes_back_undated(
            change.payload, inverse.payload_json or {}, inverse.detected_at, others
        )
    if not undone and change.kind in UNDO_ONLY:
        return None
    # Looked up before the new row is added, so no autoflush makes it the latest.
    beside = {} if undone else await _sent_step_of_that_day(local, id_community, operation, change)
    took_back = beside.get("takes_back")
    # A take-back (of a step in a draft: undone; of one sent, in a correction:
    # ``took_back``) announces nothing again.
    taken_back = (
        None
        if undone or (took_back is not None and correction is not None)
        else await _taken_back(local, id_community, operation, change, correction, at=at)
    )

    row = ChangeModel(
        id_community=id_community,
        id_sharing_operation=operation,
        kind=change.kind,
        subject_type=int(change.subject_type),
        subject_ref=change.subject_ref,
        payload_json=dict(change.payload),
        source_event_id=source_event_id,
        procedure_code=definition.code,
        status=int(ChangeStatus.PENDING),
        detected_at=at,
    )
    local.add(row)

    if undone and inverse is not None:
        holding = await _dossier(local, inverse.id_dossier)
        # A deferred change is not in what the draft notifies: undoing it leaves
        # a ready draft ready and its pieces as they are.
        notified = inverse.status == int(ChangeStatus.ATTACHED)
        inverse.status = int(ChangeStatus.CANCELLED)
        row.status = int(ChangeStatus.CANCELLED)
        row.id_dossier = holding.id
        await local.flush()
        if twin is not None:
            await _announced_again(local, change, twin, row)
        else:
            # The CRM may announce the step again, unchanged or moved: the
            # step it announces again finds it here (``_taken_back``), and
            # takes its deferral along if it had one.
            inverse.payload_json = {
                **(inverse.payload_json or {}),
                "taken_back": {
                    "by": row.id,
                    "correction_id": correction,
                    "deferred": not notified,
                },
            }
            await local.flush()
        ctx = await context_of_procedure(local, plugin, holding)
        if notified:
            await content_changed(local, ctx, holding, day)
        # Midway through a correction the draft is not emptied: the steps
        # announced again come back to it (``settle_correction``).
        waits = more_to_come(change.payload)
        if waits or not await cancel_if_emptied(local, ctx, holding, day):
            await recompute(local, ctx, holding)
        return holding.id, row.id

    # A deferred change keeps waiting when the CRM moves it (decision A, one
    # correction_id).
    carried = taken_back is not None and correction is not None and _was_deferred(taken_back)
    ctx, dossier = await draft_for(
        local,
        plugin,
        definition,
        change,
        id_community=id_community,
        day=day,
        region_of=region_of,
        context=context,
    )

    row.id_dossier = dossier.id
    row.payload_json = {**row.payload_json, **beside}
    if (
        took_back is None
        and change.subject_type == ChangeSubjectType.METER
        and correction is not None
    ):
        corrects = change.payload.get("corrects")  # filed again, with its other half
        if corrects is None:
            corrects = await _corrects(
                local, id_community, operation, change, correction, taken_back
            )
        if corrects is not None:
            row.payload_json = {**row.payload_json, "corrects": corrects}
    row.status = int(ChangeStatus.ATTACHED)
    await local.flush()
    # A change answering a deferred one waits with it (the comeback beside a
    # deferred exit): a draft never notifies one without the other.
    waits_with = None if carried else await _waits_with(local, row)
    if carried or waits_with is not None:
        if carried and taken_back is not None:
            deferral = dict((taken_back.payload_json or {}).get("deferred") or {})
        else:
            deferral = {"by": ENGINE_ACTOR, "at": at.isoformat(), "waits_with": waits_with}
        row.status = int(ChangeStatus.DEFERRED)
        row.payload_json = {**row.payload_json, "deferred": deferral}
        await local.flush()
        if carried and taken_back is not None:
            row.payload_json = {
                **row.payload_json,
                "deferral_carried": {"from": taken_back.id, "correction_id": correction},
            }
            _settle_taken_back(taken_back, row.id)
            await local.flush()
            _note(notes, "deferral_carried", dossier.id, row, taken_back, correction)
        elif taken_back is not None:
            # Announced again in the same transaction, with no correction_id:
            # waiting with the move it answers, it is deferred all the same.
            _settle_taken_back(taken_back, row.id)
            await local.flush()
        # Nothing the draft notifies changed: no step back, nothing stale.
        await recompute(local, ctx, dossier)
        return dossier.id, row.id

    if taken_back is not None:
        _settle_taken_back(taken_back, row.id)
        await local.flush()
        if correction is None:
            # The same transaction took a deferred step back and announces it
            # again, with no correction_id to say it is one correction (an
            # older crm-backend): it comes back attached, and that is audited.
            _note(notes, "deferral_lost", dossier.id, row, taken_back, None)
    if change.kind == "key_changed":
        await _supersede_keys(local, dossier, row)
    await content_changed(local, ctx, dossier, day)
    await recompute(local, ctx, dossier)
    return dossier.id, row.id


async def draft_for(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    definition: ProcedureDefinition,
    change: DetectedChange,
    *,
    id_community: int,
    day: datetime.date,
    region_of: RegionOf,
    context: dict[str, Any] | None,
) -> tuple[ProcedureContext, DossierModel]:
    """The open draft ``change`` joins, opened if there is none."""
    operation = _operation_of(definition, change)
    dossier = await open_draft(local, id_community, operation, definition, day)
    if dossier is not None:
        return await context_of_procedure(local, plugin, dossier), dossier
    ctx = await context_for(local, plugin, definition.code, definition.version)
    region = region_of(plugin.code)
    if region is None:
        raise LifecycleError(f"regulator {plugin.code} has no region in regulators.json")
    dossier = await open_procedure(
        local,
        ctx,
        id_community=id_community,
        id_sharing_operation=operation,
        region=int(region),
        variant=plugin.variant(definition, [change.fact()]),
        opened_by=OpenedBy.SYSTEM,
        day=day,
        period_key=_period_key(definition, day),
        context=context,
    )
    return ctx, dossier


async def settle_correction(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    id_community: int,
    change: DetectedChange,
    *,
    day: datetime.date,
) -> list[int]:
    """The last event of a correction is filed: every procedure the correction
    touched in the operation, the drafts it emptied cancelled."""
    touched = await local.scalars(
        select(ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_sharing_operation.is_not_distinct_from(change.id_sharing_operation),
            ChangeModel.payload_json["correction_id"].astext == correction_of(change.payload),
            ChangeModel.id_dossier.is_not(None),
        )
        .distinct()
    )
    ids = sorted(int(i) for i in touched if i is not None)
    await cancel_emptied(local, plugin, id_community, ids, day=day)
    return ids


async def cancel_emptied(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    id_community: int,
    dossier_ids: Sequence[int] | None = None,
    *,
    day: datetime.date,
) -> list[int]:
    """The system's drafts (of these, or all the community's) whose changes
    were all taken back or excluded, cancelled (``cancel_if_emptied``). One
    that never held any is a calendar procedure: it is not emptied."""
    drafts = select(DossierModel).where(
        DossierModel.id_community == id_community,
        DossierModel.status.in_(OPEN),
        DossierModel.regulator == plugin.code,
        exists().where(ChangeModel.id_dossier == DossierModel.id),
        ~exists().where(
            ChangeModel.id_dossier == DossierModel.id,
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
        ),
    )
    if dossier_ids is not None:
        drafts = drafts.where(DossierModel.id.in_(dossier_ids))
    cancelled = []
    for draft in list(await local.scalars(drafts.order_by(DossierModel.id))):
        ctx = await context_of_procedure(local, plugin, draft)
        if await cancel_if_emptied(local, ctx, draft, day):
            cancelled.append(draft.id)
    return cancelled


@dataclasses.dataclass(frozen=True)
class FilingNote:
    """What filing did that the caller audits once its transaction is
    committed: ``deferral_carried`` (a deferred change moved in the CRM stays
    deferred) or ``deferral_lost`` (it came back attached: its events carried
    no correction_id)."""

    action: str
    id_dossier: int
    payload: dict[str, Any]


async def step_announced_again(
    local: AsyncSession, id_community: int, change: DetectedChange
) -> bool:
    """Is this change a step one correction took back and now announces
    again, on the same day? Either its take-back waits in an open draft (the
    step was sent or in force: the twin, whatever the procedure), or the
    take-back cancelled the step in a draft (its ``taken_back`` marker of
    that correction, not answered yet). Then it is filed, never skipped as
    already filed, whatever else the meter holds (``engine.routing``): the
    moved step announced before it is a live change of the meter too."""
    correction = correction_of(change.payload)
    if correction is None:
        return False
    twin = await _twin_take_back(
        local, id_community, change.id_sharing_operation, change, None, correction
    )
    if twin is not None:
        return True
    taken = await _taken_back(
        local,
        id_community,
        change.id_sharing_operation,
        change,
        correction,
        at=datetime.datetime.now(datetime.UTC),
    )
    day = _day_of(change)
    return taken is not None and _own_date(taken) == day


async def _twin_take_back(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    change: DetectedChange,
    procedure_code: str | None,
    correction: str | None,
) -> ChangeModel | None:
    """The take-back this change announces again unchanged, in the same
    correction: an inverse in an open draft of this procedure (of any, for
    ``procedure_code`` None), of the same ``correction_id`` and the same
    day."""
    inverse_kind = INVERSE.get(change.kind)
    day = _day_of(change)
    if (
        correction is None
        or inverse_kind is None
        or change.subject_type != ChangeSubjectType.METER
        or not day
    ):
        return None
    twin: ChangeModel | None = await local.scalar(
        select(ChangeModel)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.kind == inverse_kind,
            ChangeModel.subject_type == int(change.subject_type),
            ChangeModel.subject_ref == change.subject_ref,
            (ChangeModel.procedure_code == procedure_code) if procedure_code else true(),
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
            ChangeModel.id_sharing_operation.is_not_distinct_from(operation),
            ChangeModel.payload_json["correction_id"].astext == correction,
            on_day(day),
            DossierModel.id_community == id_community,
            DossierModel.status.in_(OPEN),
        )
        .order_by(ChangeModel.id.desc())
        .limit(1)
    )
    return twin


async def _announced_again(
    local: AsyncSession, change: DetectedChange, twin: ChangeModel, row: ChangeModel
) -> None:
    """The step ``twin`` took back stays where it is (sent, in force): it now
    stands in the meter's sequence where it was announced again
    (``announced_again``: ``engine.effects`` orders moves by it)."""
    day = _day_of(change)
    original: ChangeModel | None = await local.scalar(
        select(ChangeModel)
        .where(
            ChangeModel.id_community == twin.id_community,
            ChangeModel.id_sharing_operation.is_not_distinct_from(twin.id_sharing_operation),
            ChangeModel.subject_type == twin.subject_type,
            ChangeModel.subject_ref == twin.subject_ref,
            ChangeModel.kind == change.kind,
            ChangeModel.id < twin.id,
            ChangeModel.status.in_(
                (
                    int(ChangeStatus.PENDING),
                    int(ChangeStatus.ATTACHED),
                    int(ChangeStatus.APPLIED),
                )
            ),
            on_day(day),
        )
        .order_by(ChangeModel.id.desc())
        .limit(1)
    )
    if original is not None:
        original.payload_json = {**(original.payload_json or {}), "announced_again": row.id}
        await local.flush()


async def _sent_step_of_that_day(
    local: AsyncSession, id_community: int, operation: int | None, change: DetectedChange
) -> dict[str, int]:
    """The step already sent (or in force) that this change takes back: an
    inverse of the meter the GRD has, on the same day (an entry filed back on
    the day of a sent exit), the latest such one, whatever was sent after it (a
    correction takes back every step from the first changed one, latest first).
    Kept as ``takes_back``: such an entry is no new entry for the member. A
    step on the day of a take-back is no take-back of it: the CRM has the step
    there again, whatever becomes of the first one. Nor is one, announced as a
    step, on the day of a step whose take-back was filed already, whatever
    became of that: the entry of that day deleted, the meter leaves on it. That
    take-back never accepted, the GRD keeps the entry, and has the exit too:
    kept as ``steps.ENDS``. So is one on the day of the entry a photo found
    (``_undoes``)."""
    inverse_kind = INVERSE.get(change.kind)
    day = _day_of(change)
    if inverse_kind is None or change.subject_type != ChangeSubjectType.METER or not day:
        return {}
    steps = await steps_of(local, id_community, operation, change.subject_ref)
    held = [s for s in steps if s.held and s.kind == inverse_kind and s.day == day]
    held = [s for s in held if s.takes_back is None]
    if not held:
        return {}
    taken = held[-1].id
    found = held[-1].enters and PHOTO_DAY in held[-1].payload
    backs = [s for s in steps if s.takes_back == taken]
    if change.payload.get("refiled_from") in {s.id for s in backs}:
        return {"takes_back": taken}  # that take-back itself, filed again
    cancelled = int(ChangeStatus.CANCELLED)  # the CRM had the step there again
    told = any(s.change.status != cancelled and "refiled" not in s.payload for s in backs)
    own = told and (correction_of(change.payload) is None or announces(change))
    own = own or (found and announces(change))
    return {ENDS if own else "takes_back": taken}


async def _taken_back(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    change: DetectedChange,
    correction: str | None,
    *,
    at: datetime.datetime,
) -> ChangeModel | None:
    """The step this change announces again, if a take-back cancelled it in a
    draft (``taken_back``, not yet answered): its deferral follows it
    (``_was_deferred``), nothing else does.

    With a ``correction_id``, a take-back of the same correction: the step
    of the same kind on the same day (announced again unchanged); else the
    step the earliest take-back of that kind in the correction cancelled (the
    step moved: crm-backend takes back from the first changed step, so the
    moved step's take-back is the earliest one; a moved step whose take-back
    cancelled nothing, the original being sent, gets none; a take-back is no
    moved step, ``_moves_a_step``). A step deleted
    is never announced again: its marker stays unanswered, and no other
    correction (another id) nor an event without one ever answers it. Without
    one (an older crm-backend), as before: the oldest deferred step a
    take-back without one cancelled in the same transaction (crm-backend
    stamps every event of a transaction with its start): a meter added again
    by hand later is not the deferred change coming back."""
    inverse_kind = INVERSE.get(change.kind)
    if change.subject_type != ChangeSubjectType.METER or inverse_kind is None:
        return None
    same_meter = (
        ChangeModel.id_community == id_community,
        ChangeModel.id_sharing_operation.is_not_distinct_from(operation),
        ChangeModel.subject_type == int(change.subject_type),
        ChangeModel.subject_ref == change.subject_ref,
    )
    candidates = [
        c
        for c in await local.scalars(
            select(ChangeModel)
            .where(
                *same_meter,
                ChangeModel.kind == change.kind,
                ChangeModel.status == int(ChangeStatus.CANCELLED),
                ChangeModel.payload_json.op("?")("taken_back"),
            )
            .order_by(ChangeModel.id)
        )
        if _open_marker(c) is not None
    ]
    day = _day_of(change)
    if correction is not None:
        mine = [c for c in candidates if (_open_marker(c) or {}).get("correction_id") == correction]
        same_day = [c for c in mine if _own_date(c) == day]
        if same_day:
            return same_day[0]
        earliest = await _earliest_take_back(local, id_community, operation, change, correction)
        if earliest is None:
            return None
        return next(
            (c for c in mine if (_open_marker(c) or {}).get("by") == earliest.id),
            None,
        )
    # Without an id: exactly as before the third review (the oldest first).
    for candidate in candidates:
        marker = _open_marker(candidate) or {}
        if marker.get("correction_id") is not None or not _was_deferred(candidate):
            continue
        taker = await local.get(ChangeModel, marker.get("by"))
        if taker is not None and taker.id_community == id_community and taker.detected_at == at:
            return candidate
    return None


async def _corrects(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    change: DetectedChange,
    correction: str,
    taken_back: ChangeModel | None,
) -> int | None:
    """The take-back this step replaces, when it is filed beside it (a sent
    step moved): two halves of one corrected step, deferred or excluded
    together (``engine.lifecycle.bound_to``). A step of a draft announced
    again keeps the one it replaced already."""
    if taken_back is not None:
        held = (taken_back.payload_json or {}).get("corrects")
        return int(held) if held is not None else None
    earliest = await _earliest_take_back(local, id_community, operation, change, correction)
    if earliest is None or earliest.status not in (
        int(ChangeStatus.ATTACHED),
        int(ChangeStatus.DEFERRED),
    ):
        return None
    return earliest.id


async def new_day_of_a_sent_step(
    local: AsyncSession, id_community: int, change: DetectedChange, steps: Sequence[Step]
) -> bool:
    """Is ``change`` the new day of a step the GRD has, whose take-back waits
    alone: since this correction, or since an earlier one whose new day this
    one took back? The two are told together: the take-back alone would say the
    step is no more."""
    correction = correction_of(change.payload)
    if correction is None:
        return False
    operation = change.id_sharing_operation
    now = datetime.datetime.now(datetime.UTC)
    before = await _taken_back(local, id_community, operation, change, correction, at=now)
    back = await _corrects(local, id_community, operation, change, correction, before)
    halves = [s for s in steps if s.payload.get("corrects") == back]
    return back is not None and all(s.change.status == int(ChangeStatus.CANCELLED) for s in halves)


def announces(change: DetectedChange) -> bool:
    """Is it surely a step of the meter? crm-backend gives its take-backs
    ``configuration_deleted``, and the steps after a deleted record too."""
    return change.payload.get("reason") != "configuration_deleted"


def _moves_a_step(change: DetectedChange, correction: str | None) -> bool:
    """Does this event of a correction announce a step on ANOTHER day than it
    was? The steps after a deleted record are announced on their own day: only
    a step it moved ``announces`` itself. Asked of a step no take-back of that
    day answers."""
    return correction is not None and announces(change)


async def _earliest_take_back(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    change: DetectedChange,
    correction: str,
) -> ChangeModel | None:
    """The take-back of the step this change moves: of the same correction,
    that of the earliest step (by its day) of its kind. None when the GRD was
    never told that step: taking it back filed nothing (``LEFT_THE_CRM``, or
    no trace of a step the annexe skipped: the steps taken back alternate), and
    the take-backs there are those of later steps. One that took back the
    GRD's step in place of the CRM's stands on the day the CRM gave it
    (``ANNOUNCED_FOR``)."""
    if not _moves_a_step(change, correction):
        return None
    steps: list[tuple[str, int, str, ChangeModel | None]] = []  # what the correction took back
    rows = list(
        await local.scalars(
            select(ChangeModel).where(
                ChangeModel.id_community == id_community,
                ChangeModel.id_sharing_operation.is_not_distinct_from(operation),
                ChangeModel.subject_type == int(change.subject_type),
                ChangeModel.subject_ref == change.subject_ref,
                ChangeModel.kind.in_((change.kind, INVERSE[change.kind])),
                or_(
                    ChangeModel.payload_json["correction_id"].astext == correction,
                    ChangeModel.payload_json[LEFT_THE_CRM].astext == correction,
                ),
            )
        )
    )
    instead = {
        (INVERSE[row.kind], row.payload_json[ANNOUNCED_FOR])
        for row in rows
        if (row.payload_json or {}).get(ANNOUNCED_FOR)
        and row.payload_json.get("correction_id") == correction
    }
    for row in rows:
        payload = row.payload_json or {}
        if payload.get(LEFT_THE_CRM) == correction:
            if (row.kind, _own_date(row)) not in instead:
                steps.append((_own_date(row), row.id, row.kind, None))
        elif payload.get("reason") == "configuration_deleted":
            day = str(payload.get(ANNOUNCED_FOR) or _own_date(row))
            steps.append((day, row.id, INVERSE[row.kind], row))
    for _day, _id, kind, take_back in sorted(steps, key=lambda s: s[:2])[:2]:
        if kind == change.kind:
            return take_back
    return None


def _open_marker(change: ChangeModel) -> Mapping[str, Any] | None:
    """A ``taken_back`` marker not answered yet, or None."""
    marker = (change.payload_json or {}).get("taken_back")
    if not isinstance(marker, Mapping) or marker.get("answered_by") is not None:
        return None
    return marker


def _was_deferred(taken_back: ChangeModel) -> bool:
    """Was the step deferred when it was taken back? A marker written before
    attached steps had one (2026-12-20) was written for a deferred step."""
    marker = (taken_back.payload_json or {}).get("taken_back") or {}
    return bool(marker.get("deferred", True)) if isinstance(marker, Mapping) else False


def _settle_taken_back(taken_back: ChangeModel, answered_by: int) -> None:
    marker = dict((taken_back.payload_json or {}).get("taken_back") or {})
    taken_back.payload_json = {
        **(taken_back.payload_json or {}),
        "taken_back": {**marker, "answered_by": answered_by},
    }


def _note(
    notes: list[FilingNote] | None,
    action: str,
    id_dossier: int,
    row: ChangeModel,
    taken_back: ChangeModel,
    correction: str | None,
) -> None:
    if notes is None:
        return
    notes.append(
        FilingNote(
            action=action,
            id_dossier=id_dossier,
            payload={
                "change": row.id,
                "taken_back": taken_back.id,
                "correction_id": correction,
                "deferred": (taken_back.payload_json or {}).get("deferred"),
            },
        )
    )


async def _supersede_keys(local: AsyncSession, dossier: DossierModel, latest: ChangeModel) -> None:
    """An operation has one key at a time: a new key in the draft replaces the
    one the draft already held from that day on or later, which is notified to
    nobody. One from an earlier day stays: it applies until the new one."""
    day = _key_day(latest)
    for older in await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == dossier.id_community,
            ChangeModel.id_dossier == dossier.id,
            ChangeModel.kind == "key_changed",
            ChangeModel.status == int(ChangeStatus.ATTACHED),
            ChangeModel.id != latest.id,
        )
    ):
        if day and _key_day(older) and _key_day(older) < day:
            continue
        older.status = int(ChangeStatus.CANCELLED)
        older.payload_json = {**(older.payload_json or {}), "superseded_by": latest.id}
    await local.flush()


def _key_day(change: ChangeModel) -> str:
    """The first day of a key, as crm-backend says it (``start_date``)."""
    payload = change.payload_json or {}
    return str(payload.get("start_date") or payload.get("effective_date") or "")[:10]


async def _dossier(local: AsyncSession, dossier_id: int | None) -> DossierModel:
    dossier = await local.get(DossierModel, dossier_id) if dossier_id is not None else None
    if dossier is None:
        raise LifecycleError(f"change refers to missing procedure {dossier_id}")
    return dossier


async def context_of_procedure(
    local: AsyncSession, plugin: RegulatorPlugin, dossier: DossierModel
) -> ProcedureContext:
    """The context of the version the procedure was opened under, which may no
    longer be the one in force."""
    row = await local.get(ProcedureDefinitionModel, dossier.id_procedure_definition)
    if row is None:
        raise LifecycleError(f"procedure {dossier.id} has no definition")
    return await context_for(local, plugin, row.code, row.version)


def _operation_of(definition: ProcedureDefinition, change: DetectedChange) -> int | None:
    per_operation = definition.procedure_scope == ProcedureScope.OPERATION
    return change.id_sharing_operation if per_operation else None


def _period_key(definition: ProcedureDefinition, day: datetime.date) -> str | None:
    return str(day.year) if definition.opens_annually else None


async def open_draft(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    definition: ProcedureDefinition,
    day: datetime.date,
) -> DossierModel | None:
    """The open draft of the definition's family."""
    key = _period_key(definition, day)
    return await _open_draft(local, id_community, operation, definition.family, key)


async def _open_draft(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    family: str,
    period_key: str | None,
) -> DossierModel | None:
    draft: DossierModel | None = await local.scalar(
        select(DossierModel).where(
            DossierModel.id_community == id_community,
            DossierModel.family == family,
            DossierModel.status.in_(OPEN),
            DossierModel.id_sharing_operation.is_not_distinct_from(operation),
            DossierModel.period_key.is_not_distinct_from(period_key),
        )
    )
    return draft


async def _open_inverse(
    local: AsyncSession,
    id_community: int,
    operation: int | None,
    change: DetectedChange,
    procedure_code: str,
) -> ChangeModel | None:
    """The inverse of ``change`` still waiting in an open draft of this
    procedure, deferred or not: the move ``change`` takes back (``_undoes``),
    that of its own day whatever was filed since (a step of a draft may be
    dated before a sent one, whose take-back is filed first), or the latest,
    which it answers."""
    inverse_kind = INVERSE.get(change.kind)
    if inverse_kind is None:
        return None
    inverse: ChangeModel | None = await local.scalar(
        select(ChangeModel)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.kind == inverse_kind,
            ChangeModel.subject_type == int(change.subject_type),
            ChangeModel.subject_ref == change.subject_ref,
            ChangeModel.procedure_code == procedure_code,
            # A deferred change stays on its draft until that one is sent.
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
            ChangeModel.id_sharing_operation.is_not_distinct_from(operation),
            DossierModel.status.in_(OPEN),
        )
        .order_by(_first_undone(change, true()), ChangeModel.id.desc())
        .limit(1)
    )
    return inverse


async def _waits_with(local: AsyncSession, row: ChangeModel) -> int | None:
    if row.subject_type != int(ChangeSubjectType.METER) or row.kind not in INVERSE:
        return None
    steps = await steps_of(local, row.id_community, row.id_sharing_operation, row.subject_ref)
    step = next((s for s in steps if s.id == row.id), None)
    return waits_for(step, steps) if step is not None else None


def _day_of(change: DetectedChange) -> str:
    return str(change.payload.get("effective_date") or "")[:10]


def _by_day(change: ChangeModel) -> tuple[str, int]:
    return _own_date(change), change.id


def _undoes(change: DetectedChange, inverse: ChangeModel) -> bool:
    """Does ``change`` take back the move ``inverse`` filed, rather than make
    one of its own? A meter out on one day and back on a later one (or in, then
    out later) is two moves the GRD must hear of. The core takes a step back on
    the date it announced it (crm-backend ``membershipCorrection``), so the
    dates decide: the same day, it undoes; another day, only a deleted meter
    (reason ``meter_deleted``: the meter and its history are gone) undoes.
    ``configuration_deleted`` says nothing either way: crm-backend gives it to
    the steps it takes back after a record is deleted, and to the steps after
    that record it announces again (``recordMembershipAfterDeletion``), which
    are moves. A step the baseline found is taken back on its day in the CRM
    (``steps.PHOTO_DAY``), but an entry only by a take-back: a meter taken out
    the day its record starts, that record written over, left all the same. One
    whose day nobody knows comes before every dated
    one: the exit planned of a meter the GRD never heard of is told after its
    entry, and only the take-back of that very step undoes it
    (``_takes_back_undated``). A ``change`` that has no date itself undoes."""
    if change.subject_type != ChangeSubjectType.METER:
        return True
    day = _day_of(change)
    if not day or change.payload.get("reason") == "meter_deleted":
        return True
    if day != _own_date(inverse):
        return False
    found = inverse.kind in METER_ADDITIONS and PHOTO_DAY in (inverse.payload_json or {})
    return not found or not announces(change)


def _takes_back_undated(
    back: Mapping[str, Any],
    undated: Mapping[str, Any],
    answered: datetime.datetime,
    others: Sequence[Step],
) -> bool:
    """Is ``back``, a dated step, the core taking back ``undated``, a step the
    baseline found without a day: its record in the CRM moved, or deleted? Not
    a step of the meter (``announces``), not even on the day that record starts:
    the photo's record may be a later one of a long stay. A take-back comes on
    the day the step was announced: for an entry, no later than the start of the
    record the photo found; for an exit, whose day the photo does not say, a day
    gone by when it was answered, and none of the meter's ``others`` was filed
    for."""
    if back.get("reason") != "configuration_deleted":
        return False
    day = str(back.get("effective_date") or "")[:10]
    if start := undated.get("start_date"):
        return day <= str(start)[:10]
    if day > answered.astimezone(BRUSSELS).date().isoformat():
        return False
    return all(s.day != day for s in others)


async def _active_changes(local: AsyncSession, dossier: DossierModel) -> list[ChangeModel]:
    return list(
        await local.scalars(
            select(ChangeModel)
            .where(
                ChangeModel.id_community == dossier.id_community,
                ChangeModel.id_dossier == dossier.id,
                ChangeModel.status == int(ChangeStatus.ATTACHED),
            )
            .order_by(ChangeModel.id)
        )
    )


async def content_changed(
    local: AsyncSession, ctx: ProcedureContext, dossier: DossierModel, day: datetime.date
) -> None:
    """What the draft holds changed: its generated pieces are outdated, and a
    READY draft goes back to draft (spec, "retour en Brouillon si nouveau
    changement")."""
    await mark_generated_stale(local, dossier)
    if dossier.status == int(ProcedureStatus.READY):
        await take_automatic_edge(
            local, ctx, dossier, ProcedureStatus.DRAFT, day=day, context={"reason": "new_change"}
        )


async def recompute(local: AsyncSession, ctx: ProcedureContext, dossier: DossierModel) -> None:
    """Step 6: the procedure's variant, reference GRD, pieces and next action,
    from its active changes."""
    changes = await _active_changes(local, dossier)
    facts = tuple(
        ChangeFact(
            kind=c.kind,
            subject_type=ChangeSubjectType(c.subject_type),
            subject_ref=c.subject_ref,
            payload=c.payload_json,
        )
        for c in changes
    )
    # A converted July draft keeps its variant: it has no change rows for what
    # July held, and migration 0003 chose the route that cannot under-notify.
    if dossier.opened_by != int(OpenedBy.MIGRATION):
        variant = ctx.plugin.variant(ctx.definition, facts)
        if variant is not None and variant not in ctx.definition.variants:
            raise LifecycleError(f"{ctx.plugin.code} chose unknown variant {variant!r}")
        dossier.variant = variant

    grds = {str(c.payload_json["grd"]) for c in changes if c.payload_json.get("grd")}
    if dossier.grd_ref is None and len(grds) == 1:
        dossier.grd_ref = grds.pop()

    requirements = ctx.plugin.required_documents(
        ProcedureFacts(
            definition=ctx.definition,
            variant=dossier.variant,
            id_community=dossier.id_community,
            id_sharing_operation=dossier.id_sharing_operation,
            changes=facts,
            requested_effective_date=dossier.requested_effective_date,
            effective_date=dossier.effective_date,
        )
    )
    await sync_pieces(local, dossier, requirements)
    await refresh_next_action(local, ctx, dossier)


async def refile_change(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    change: ChangeModel,
    *,
    day: datetime.date,
    region_of: RegionOf = region_for_regulator,
) -> DossierModel:
    """Move a deferred change into the open draft of its family (created if
    none): "reporter à la prochaine démarche". The row moves, it is not copied,
    so it keeps its source event and stays unique per (event, procedure)."""
    entry = plugin.catalogue().in_force(change.procedure_code, day)
    if entry is None:
        raise LifecycleError(f"{plugin.code} has no {change.procedure_code} in force on {day}")
    definition = entry.definition
    period_key = str(day.year) if definition.opens_annually else None
    dossier = await _open_draft(
        local, change.id_community, change.id_sharing_operation, definition.family, period_key
    )
    if dossier is None:
        ctx = await context_for(local, plugin, definition.code, definition.version)
        region = region_of(plugin.code)
        if region is None:
            raise LifecycleError(f"regulator {plugin.code} has no region in regulators.json")
        detected = DetectedChange(
            kind=change.kind,
            subject_type=ChangeSubjectType(change.subject_type),
            subject_ref=change.subject_ref,
            id_sharing_operation=change.id_sharing_operation,
            payload=change.payload_json,
        )
        dossier = await open_procedure(
            local,
            ctx,
            id_community=change.id_community,
            id_sharing_operation=change.id_sharing_operation,
            region=int(region),
            variant=plugin.variant(definition, [detected.fact()]),
            opened_by=OpenedBy.SYSTEM,
            day=day,
            period_key=period_key,
            context={"reason": "deferred", "change": change.id},
        )
    else:
        ctx = await context_of_procedure(local, plugin, dossier)
    change.status = int(ChangeStatus.ATTACHED)
    change.id_dossier = dossier.id
    await local.flush()
    await content_changed(local, ctx, dossier, day)
    await recompute(local, ctx, dossier)
    return dossier


async def piece_rendered(
    local: AsyncSession, registry: PluginRegistry, piece: DocumentModel, *, day: datetime.date
) -> bool:
    """A generated piece of an engine procedure got its rendered version: it is
    ready, and the procedure's readiness follows. A July document (no ``kind``)
    is left alone: there a human marks it ready. Returns whether it moved."""
    if piece.kind != int(DocumentKind.GENERATED) or piece.status not in (
        int(ProcedureDocumentStatus.MISSING),
        int(ProcedureDocumentStatus.STALE),
    ):
        return False
    dossier = await local.get(DossierModel, piece.id_dossier)
    plugin = plugin_for(registry, dossier.regulator) if dossier is not None else None
    if dossier is None or plugin is None:
        return False
    ctx = await context_of_procedure(local, plugin, dossier)
    await supply_piece(
        local,
        ctx,
        dossier,
        piece,
        status=ProcedureDocumentStatus.READY,
        day=day,
        actor="system:docgen",
        context={"reason": "rendered"},
    )
    return True
