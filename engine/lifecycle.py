"""A procedure's life: its journaled steps, its deadlines, its pieces.

Shared by the event router, the API and the daily jobs, so the three cannot
drift. Everything works in the caller's transaction and never commits.

The journal writes the status (``propagate_journal_head``): a step change is
an appended ``status_event`` row, then a refresh, never an assignment.
Entering a step is also an *event* for the catalogue (``step:<code>``): the
rules it closes are met, the rules it anchors start. One deadline per rule is
open at a time; re-entering a step does not restart a clock still running.

A deadline the community let pass is MISSED (``engine.jobs``) but not resolved:
it still counts for the next action's due date, so the dashboard keeps showing
it overdue, and the event that meets it still meets it, late. A new clock for
the same rule supersedes it.

The procedure's effect date is its EFFECT deadline: when a rule of that kind
starts, its due date (never before the date the community asked for) becomes
``dossier.effective_date``.

Entering a step settles the procedure's changes: refused with it, excluded
when it is cancelled, applied when it goes in force. Going in force writes the
core first (``engine.effects``), so ``move_to_step`` refuses to put a
procedure carrying a tracked change in force unless the caller says the core
already has it (``effects_written``).
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine.calendar import WorkingCalendar
from engine.catalogue import ProcedureDefinition, step_event
from engine.contracts import (
    TRACKED_CHANGE_KINDS,
    DocumentRequirement,
    RegulatorPlugin,
)
from engine.deadlines import due_date
from engine.events import INVERSE
from engine.steps import OUT_OF_CORRECTION, correction_of
from engine.templates import template_in_force
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    DeadlineKind,
    DeadlineStatus,
    DocOrigin,
    DocumentKind,
    OpenedBy,
    ProcedureDocumentStatus,
    ProcedureStatus,
    SubjectType,
)
from shared.models.local_models import (
    ChangeModel,
    DeadlineModel,
    DeadlineRuleModel,
    DocumentModel,
    DocumentVersionModel,
    DossierModel,
    ProcedureDefinitionModel,
    StatusEventModel,
)

ENGINE_ACTOR = "system:engine"

# Entering one of these ends the procedure: its running clocks are cancelled.
# A refusal or a procedure in force keeps them (appeal periods, the effect).
_ENDS_THE_CLOCKS = (ProcedureStatus.CANCELLED, ProcedureStatus.LAPSED)

# Not resolved yet: running, or let pass by the community.
UNRESOLVED = (int(DeadlineStatus.OPEN), int(DeadlineStatus.MISSED))

# A piece in one of these statuses counts as there.
_PIECE_THERE = (ProcedureDocumentStatus.READY, ProcedureDocumentStatus.SIGNED)


class LifecycleError(Exception):
    """A move the catalogue does not allow, or a catalogue the database lacks."""


@dataclass(frozen=True)
class ProcedureContext:
    """What every operation on a procedure of one definition needs."""

    plugin: RegulatorPlugin
    definition: ProcedureDefinition
    id_definition: int
    rule_ids: dict[str, int]
    calendar: WorkingCalendar


async def context_for(
    session: AsyncSession, plugin: RegulatorPlugin, code: str, version: int
) -> ProcedureContext:
    entry = plugin.catalogue().get(code, version)
    if entry is None:
        raise LifecycleError(f"{plugin.code} has no {code} v{version}")
    id_definition = await session.scalar(
        select(ProcedureDefinitionModel.id).where(
            ProcedureDefinitionModel.regulator == plugin.code,
            ProcedureDefinitionModel.code == code,
            ProcedureDefinitionModel.version == version,
            ProcedureDefinitionModel.content_sha256.is_not(None),
        )
    )
    if id_definition is None:
        raise LifecycleError(
            f"{plugin.code} {code} v{version} is not in procedure_definition: "
            f"the catalogue sync has not run"
        )
    rules = await session.execute(
        select(DeadlineRuleModel.code, DeadlineRuleModel.id).where(
            DeadlineRuleModel.id_procedure_definition == id_definition
        )
    )
    return ProcedureContext(
        plugin=plugin,
        definition=entry.definition,
        id_definition=id_definition,
        rule_ids={code: rule_id for code, rule_id in rules.tuples() if code is not None},
        calendar=WorkingCalendar(plugin.calendar()),
    )


# -- the journal ------------------------------------------------------------


async def _journal(
    session: AsyncSession,
    subject: DossierModel | DocumentModel,
    *,
    to_status: int,
    to_step: str | None = None,
    actor: str,
    context: dict[str, Any] | None = None,
    birth: bool = False,
) -> StatusEventModel:
    is_dossier = isinstance(subject, DossierModel)
    from_step = subject.step if isinstance(subject, DossierModel) and not birth else None
    event = StatusEventModel(
        id_community=subject.id_community,
        subject_type=int(SubjectType.DOSSIER if is_dossier else SubjectType.DOCUMENT),
        subject_id=subject.id,
        from_status=None if birth else subject.status,
        to_status=int(to_status),
        from_step=from_step,
        to_step=to_step,
        actor_id=actor,
        context_json=context or {},
    )
    session.add(event)
    await session.flush()
    await session.refresh(subject, attribute_names=["status", "step"] if is_dossier else ["status"])
    return event


# -- deadlines --------------------------------------------------------------


async def _open_deadlines(
    session: AsyncSession, dossier: DossierModel, *, statuses: tuple[int, ...] = UNRESOLVED
) -> dict[str, DeadlineModel]:
    rows = await session.scalars(
        select(DeadlineModel).where(
            DeadlineModel.id_community == dossier.id_community,
            DeadlineModel.id_dossier == dossier.id,
            DeadlineModel.status.in_(statuses),
        )
    )
    return {row.deadline_type: row for row in rows}


async def start_rules(
    session: AsyncSession,
    ctx: ProcedureContext,
    dossier: DossierModel,
    event: str,
    *,
    anchor: datetime.date,
    journal_event_id: int | None = None,
    correspondence_id: int | None = None,
) -> list[DeadlineModel]:
    """Open a deadline for each rule ``event`` anchors, counted from ``anchor``."""
    unresolved = await _open_deadlines(session, dossier)
    started = []
    for rule in ctx.definition.rules_started_by(event, dossier.variant):
        previous = unresolved.get(rule.code)
        if previous is not None and previous.status == int(DeadlineStatus.OPEN):
            continue
        if previous is not None:  # missed: the new clock supersedes it
            previous.status = int(DeadlineStatus.CANCELLED)
            previous.resolved_at = datetime.datetime.now(datetime.UTC)
        due = due_date(rule, ctx.calendar, anchor=anchor)
        if rule.kind_of_deadline == DeadlineKind.EFFECT:
            due = effect_date(due, dossier.requested_effective_date)
            dossier.effective_date = due
        deadline = DeadlineModel(
            id_community=dossier.id_community,
            id_dossier=dossier.id,
            deadline_type=rule.code,
            due_date=due,
            status=int(DeadlineStatus.OPEN),
            recurring=False,
            derived_from_event_id=journal_event_id,
            derived_from_correspondence_id=correspondence_id,
            id_deadline_rule=ctx.rule_ids.get(rule.code),
            party=int(rule.deadline_party),
            kind=int(rule.kind_of_deadline),
        )
        session.add(deadline)
        started.append(deadline)
    await session.flush()
    return started


def effect_date(computed: datetime.date, requested: datetime.date | None) -> datetime.date:
    """The effect date: the one the catalogue's rule counts, or the later date
    the community asked for."""
    return max(computed, requested) if requested is not None else computed


async def start_annual_rules(
    session: AsyncSession,
    ctx: ProcedureContext,
    dossier: DossierModel,
    *,
    period_year: int,
    journal_event_id: int | None = None,
) -> list[DeadlineModel]:
    running = await _open_deadlines(session, dossier)
    started = []
    for rule in ctx.definition.annual_rules(dossier.variant):
        if rule.code in running:
            continue
        deadline = DeadlineModel(
            id_community=dossier.id_community,
            id_dossier=dossier.id,
            deadline_type=rule.code,
            due_date=due_date(rule, ctx.calendar, period_year=period_year),
            status=int(DeadlineStatus.OPEN),
            recurring=False,
            derived_from_event_id=journal_event_id,
            id_deadline_rule=ctx.rule_ids.get(rule.code),
            party=int(rule.deadline_party),
            kind=int(rule.kind_of_deadline),
        )
        session.add(deadline)
        started.append(deadline)
    await session.flush()
    return started


async def close_rules(
    session: AsyncSession, ctx: ProcedureContext, dossier: DossierModel, event: str
) -> list[DeadlineModel]:
    """Mark met the deadlines ``event`` closes, missed ones included (late)."""
    running = await _open_deadlines(session, dossier)
    now = datetime.datetime.now(datetime.UTC)
    met = []
    for rule in ctx.definition.rules_closed_by(event, dossier.variant):
        deadline = running.get(rule.code)
        if deadline is not None:
            deadline.status = int(DeadlineStatus.MET)
            deadline.resolved_at = now
            met.append(deadline)
    await session.flush()
    return met


async def _cancel_running(session: AsyncSession, dossier: DossierModel) -> None:
    now = datetime.datetime.now(datetime.UTC)
    for deadline in (await _open_deadlines(session, dossier)).values():
        deadline.status = int(DeadlineStatus.CANCELLED)
        deadline.resolved_at = now
    await session.flush()


async def refresh_next_action(
    session: AsyncSession, ctx: ProcedureContext, dossier: DossierModel
) -> None:
    """``next_action_code`` from the step, ``next_action_due`` from the
    soonest unresolved deadline (a missed one included, so it shows overdue):
    what the dashboard shows without opening it."""
    step = ctx.definition.step(str(dossier.step))
    dossier.next_action_code = str(step.next_action.code)
    dossier.next_action_due = await session.scalar(
        select(func.min(DeadlineModel.due_date)).where(
            DeadlineModel.id_community == dossier.id_community,
            DeadlineModel.id_dossier == dossier.id,
            DeadlineModel.status.in_(UNRESOLVED),
        )
    )
    await session.flush()


# -- steps ------------------------------------------------------------------


async def open_procedure(
    session: AsyncSession,
    ctx: ProcedureContext,
    *,
    id_community: int,
    id_sharing_operation: int | None,
    region: int,
    variant: str | None,
    opened_by: OpenedBy,
    day: datetime.date,
    period_key: str | None = None,
    actor: str = ENGINE_ACTOR,
    context: dict[str, Any] | None = None,
    step: str | None = None,
) -> DossierModel:
    """A new procedure, born in the journal on the definition's initial step,
    or on ``step`` for one that enters OptimCE further along (already sent
    when the baseline was confirmed): it is never a draft, even for a moment,
    so it cannot collide with the family's open draft."""
    definition = ctx.definition
    if variant is not None and variant not in definition.variants:
        raise LifecycleError(f"{definition.code} has no variant {variant!r}")
    initial = definition.step(step or definition.initial_step)
    dossier = DossierModel(
        id_community=id_community,
        id_sharing_operation=id_sharing_operation,
        # Born with the journal head's values: the INSERT is not a direct
        # write (the guard is on UPDATE), and the deferred check compares them.
        status=int(initial.common_status),
        step=initial.code,
        region=region,
        id_procedure_definition=ctx.id_definition,
        regulator=ctx.plugin.code,
        family=definition.family,
        scope=int(definition.procedure_scope),
        variant=variant,
        opened_by=int(opened_by),
        period_key=period_key,
        metadata_json={},
    )
    session.add(dossier)
    await session.flush()
    event = await _journal(
        session,
        dossier,
        to_status=int(initial.common_status),
        to_step=initial.code,
        actor=actor,
        context=context,
        birth=True,
    )
    await start_rules(
        session, ctx, dossier, step_event(initial.code), anchor=day, journal_event_id=event.id
    )
    if period_key is not None and period_key.isdigit():
        await start_annual_rules(
            session, ctx, dossier, period_year=int(period_key), journal_event_id=event.id
        )
    await refresh_next_action(session, ctx, dossier)
    return dossier


async def move_to_step(
    session: AsyncSession,
    ctx: ProcedureContext,
    dossier: DossierModel,
    to_step: str,
    *,
    day: datetime.date,
    actor: str = ENGINE_ACTOR,
    context: dict[str, Any] | None = None,
    effects_written: bool = False,
) -> StatusEventModel:
    """Take one edge of the catalogue, journaled, with its deadlines, and
    settle the procedure's changes on the way."""
    definition = ctx.definition
    if not definition.allows(str(dossier.step), to_step, dossier.variant):
        raise LifecycleError(
            f"{definition.code} ({dossier.variant or 'no variant'}) has no edge "
            f"{dossier.step} -> {to_step}"
        )
    target = definition.step(to_step)
    await _settle_changes(session, dossier, target.common_status, effects_written=effects_written)
    event = await _journal(
        session,
        dossier,
        to_status=int(target.common_status),
        to_step=to_step,
        actor=actor,
        context=context,
    )
    await close_rules(session, ctx, dossier, step_event(to_step))
    if target.common_status in _ENDS_THE_CLOCKS:
        await _cancel_running(session, dossier)
    else:
        await start_rules(
            session, ctx, dossier, step_event(to_step), anchor=day, journal_event_id=event.id
        )
    await refresh_next_action(session, ctx, dossier)
    if target.common_status in (ProcedureStatus.REFUSED, ProcedureStatus.LAPSED):
        # What waits in a draft for a step the GRD does not have any more.
        from engine.tidying import tidy_after  # it files, on top of this module

        await tidy_after(
            session, ctx.plugin, dossier.id_community, [dossier.id], day=day, refused=True
        )
    return event


async def answer_of(session: AsyncSession, change: ChangeModel) -> ChangeModel | None:
    """The move that answers ``change`` in its draft: the next change filed
    there about the same meter, when it is the inverse (the comeback after an
    exit, the exit after an entry), still attached or deferred. Deferring or
    excluding ``change`` takes it along: a draft never notifies a comeback
    without the exit it answers, nor the exit of a meter it does not add."""
    inverse_kind = INVERSE.get(change.kind)
    if (
        inverse_kind is None
        or change.subject_type != int(ChangeSubjectType.METER)
        or change.id_dossier is None
    ):
        return None
    following: ChangeModel | None = await session.scalar(
        select(ChangeModel)
        .where(
            ChangeModel.id_community == change.id_community,
            ChangeModel.id_dossier == change.id_dossier,
            ChangeModel.id_sharing_operation.is_not_distinct_from(change.id_sharing_operation),
            ChangeModel.subject_type == change.subject_type,
            ChangeModel.subject_ref == change.subject_ref,
            ChangeModel.kind.in_((change.kind, inverse_kind)),
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
            ChangeModel.id > change.id,
        )
        .order_by(ChangeModel.id)
        .limit(1)
    )
    if following is None or following.kind != inverse_kind:
        return None
    return following


async def bound_to(session: AsyncSession, change: ChangeModel) -> list[ChangeModel]:
    """What is deferred or excluded with ``change``, oldest first:

    - of a corrected step, the other half, whichever the manager names. A step
      the GRD already has, moved in the CRM, is filed as its take-back and the
      step on its new day; one deleted, as the take-backs of the two steps it
      made. One half sent alone tells the GRD a meter leaves that stays (or
      stays that leaves). What answers the step stays: without the correction,
      it answers the step as the GRD has it;
    - of any other, the move that answers it (``answer_of``), that one only."""
    held = list(
        await session.scalars(
            select(ChangeModel)
            .where(
                ChangeModel.id_community == change.id_community,
                ChangeModel.id_dossier == change.id_dossier,
                ChangeModel.id_sharing_operation.is_not_distinct_from(change.id_sharing_operation),
                ChangeModel.subject_type == change.subject_type,
                ChangeModel.subject_ref == change.subject_ref,
                ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
            )
            .order_by(ChangeModel.id)
        )
    )
    bound = with_halves(change, held)
    if len(bound) == 1 and (answer := await answer_of(session, change)) is not None:
        bound |= with_halves(answer, held)
    return [bound[i] for i in sorted(bound) if i != change.id]


def with_halves(change: ChangeModel, held: Sequence[ChangeModel]) -> dict[int, ChangeModel]:
    """``change`` and, of ``held``, the other halves of its corrected step."""
    found, waiting = {change.id: change}, [change]
    while waiting:
        current = waiting.pop()
        for other in held:
            if other.id not in found and _halves(other, current):
                found[other.id] = other
                waiting.append(other)
    return found


def _halves(one: ChangeModel, two: ChangeModel) -> bool:
    """Two halves of one corrected step (``filing``: ``takes_back``, a step the
    GRD has taken back; ``corrects``, the take-back a moved step replaces)."""
    a, b = one.payload_json or {}, two.payload_json or {}

    def correction(payload: Mapping[str, Any]) -> str | None:
        return correction_of(payload) or payload.get(OUT_OF_CORRECTION)

    if one.id == b.get("corrects") or two.id == a.get("corrects"):
        return True
    return (
        a.get("takes_back") is not None
        and b.get("takes_back") is not None
        and correction(a) is not None
        and correction(a) == correction(b)
    )


async def cancel_if_emptied(
    session: AsyncSession, ctx: ProcedureContext, dossier: DossierModel, day: datetime.date
) -> bool:
    """A draft the system opened, left with no change and no file, is cancelled
    (if the catalogue lets the engine take that edge). One a person opened, or
    worked on, stays. So does one a deferred change still waits on: that change
    moves to the next draft when a person sends or cancels this one, and
    nothing would file it again if the engine cancelled it."""
    if dossier.opened_by != int(OpenedBy.SYSTEM) or dossier.status not in (
        int(ProcedureStatus.DRAFT),
        int(ProcedureStatus.READY),
    ):
        return False
    held = await session.scalar(
        select(func.count(ChangeModel.id)).where(
            ChangeModel.id_community == dossier.id_community,
            ChangeModel.id_dossier == dossier.id,
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))),
        )
    )
    if held:
        return False
    versions = await session.scalar(
        select(func.count(DocumentVersionModel.id))
        .join(DocumentModel, DocumentModel.id == DocumentVersionModel.id_document)
        .where(DocumentModel.id_dossier == dossier.id)
    )
    if versions:
        return False
    context = {"reason": "compensated"}
    if dossier.status == int(ProcedureStatus.READY) and not await take_automatic_edge(
        # Ready still, when only deferred changes left it.
        session,
        ctx,
        dossier,
        ProcedureStatus.DRAFT,
        day=day,
        context=context,
    ):
        return False
    return await take_automatic_edge(
        session, ctx, dossier, ProcedureStatus.CANCELLED, day=day, context=context
    )


def path_to(
    definition: ProcedureDefinition, source: str, status: ProcedureStatus, variant: str | None
) -> list[str]:
    """The shortest run of steps from ``source`` to the first step of common
    status ``status``, along the variant's edges (``source`` excluded). Empty
    when none leads there."""
    steps = {s.code: s for s in definition.steps}
    previous: dict[str, str] = {}
    queue = [source]
    while queue:
        current = queue.pop(0)
        if current != source and steps[current].common_status == status:
            path = [current]
            while previous[path[0]] != source:
                path.insert(0, previous[path[0]])
            return path
        for edge in definition.transitions:
            if (
                edge.source == current
                and edge.target not in previous
                and edge.target != source
                and definition.allows(current, edge.target, variant)
            ):
                previous[edge.target] = current
                queue.append(edge.target)
    return []


async def take_automatic_edge(
    session: AsyncSession,
    ctx: ProcedureContext,
    dossier: DossierModel,
    status: ProcedureStatus,
    *,
    day: datetime.date,
    context: dict[str, Any] | None = None,
    effects_written: bool = False,
) -> bool:
    """Move to a step of common status ``status`` if the catalogue lets the
    engine do it from here. False when it does not."""
    edge = ctx.definition.automatic_edge_to(str(dossier.step), status, dossier.variant)
    if edge is None:
        return False
    await move_to_step(
        session,
        ctx,
        dossier,
        edge.target,
        day=day,
        context=context,
        effects_written=effects_written,
    )
    return True


class EffectsNotWrittenError(LifecycleError):
    """A procedure carrying tracked changes was put in force without its
    effects in the core: they go first (``engine.effects``)."""


# What entering a step of this common status does to the procedure's changes.
_SETTLES: dict[ProcedureStatus, tuple[tuple[int, ...], ChangeStatus]] = {
    ProcedureStatus.REFUSED: (
        (int(ChangeStatus.ATTACHED), int(ChangeStatus.APPLIED)),
        ChangeStatus.REFUSED,
    ),
    ProcedureStatus.CANCELLED: ((int(ChangeStatus.ATTACHED),), ChangeStatus.EXCLUDED),
    ProcedureStatus.IN_FORCE: ((int(ChangeStatus.ATTACHED),), ChangeStatus.APPLIED),
}


async def _settle_changes(
    session: AsyncSession,
    dossier: DossierModel,
    status: ProcedureStatus,
    *,
    effects_written: bool,
) -> None:
    """Refused with the procedure; excluded when it is cancelled (nothing will
    carry them); applied when it goes in force. APPLIED is refused too: the
    correction of a converted July procedure closed with no outcome."""
    settles = _SETTLES.get(status)
    if settles is None:
        return
    statuses, to = settles
    changes = list(
        await session.scalars(
            select(ChangeModel).where(
                ChangeModel.id_community == dossier.id_community,
                ChangeModel.id_dossier == dossier.id,
                ChangeModel.status.in_(statuses),
            )
        )
    )
    if (
        status == ProcedureStatus.IN_FORCE
        and not effects_written
        and any(
            c.kind in TRACKED_CHANGE_KINDS and c.id_sharing_operation is not None for c in changes
        )
    ):
        raise EffectsNotWrittenError(
            f"procedure {dossier.id} carries tracked changes: its effects go to the core first"
        )
    now = datetime.datetime.now(datetime.UTC).isoformat()
    # A cancelled procedure notifies nothing: the move answering one of its
    # changes, if the manager deferred it alone, answers nothing either (the
    # comeback of a meter whose exit is not notified, the exit of a meter not
    # added): excluded with it, never released alone into the next draft.
    answers: list[tuple[ChangeModel, int]] = []
    if to == ChangeStatus.EXCLUDED:
        for change in changes:
            for bound in await bound_to(session, change):
                if bound.status == int(ChangeStatus.DEFERRED) and all(
                    bound.id != other.id for other, _answered in answers
                ):
                    answers.append((bound, change.id))
    for change in changes:
        change.status = int(to)
        if to == ChangeStatus.EXCLUDED:
            change.payload_json = {
                **(change.payload_json or {}),
                "excluded": {"reason": "procedure_cancelled", "by": ENGINE_ACTOR, "at": now},
            }
    for answer, answered in answers:
        answer.status = int(ChangeStatus.EXCLUDED)
        answer.payload_json = {
            **(answer.payload_json or {}),
            "excluded": {
                "reason": "answers_excluded",
                "answers": answered,
                "by": ENGINE_ACTOR,
                "at": now,
            },
        }
    await session.flush()


# -- pieces -----------------------------------------------------------------


async def pieces_of(session: AsyncSession, dossier: DossierModel) -> list[DocumentModel]:
    return list(
        await session.scalars(
            select(DocumentModel)
            .where(
                DocumentModel.id_community == dossier.id_community,
                DocumentModel.id_dossier == dossier.id,
            )
            .order_by(DocumentModel.id)
        )
    )


async def sync_pieces(
    session: AsyncSession,
    dossier: DossierModel,
    requirements: list[DocumentRequirement],
    *,
    actor: str = ENGINE_ACTOR,
) -> list[DocumentModel]:
    """Make the procedure's pieces what the plugin requires. A piece no longer
    required is kept (it may hold versions) and marked not required. Returns
    the pieces created."""
    existing = {(d.requirement_code, d.id_member): d for d in await pieces_of(session, dossier)}
    created = []
    for requirement in requirements:
        condition = dict(requirement.condition) if requirement.condition else None
        piece = existing.pop((requirement.code, requirement.id_member), None)
        if piece is not None:
            if (piece.required, piece.condition_json) != (requirement.required, condition):
                piece.required = requirement.required
                piece.condition_json = condition
            continue
        # Pinned at birth: the procedure keeps the form version of its
        # creation. A received piece is never rendered.
        template = (
            await template_in_force(
                session,
                id_community=dossier.id_community,
                region=dossier.region,
                doc_type=requirement.code,
            )
            if requirement.kind != DocumentKind.RECEIVED
            else None
        )
        piece = DocumentModel(
            id_community=dossier.id_community,
            id_dossier=dossier.id,
            id_template=template.id if template is not None else None,
            doc_type=requirement.code,
            origin=int(
                DocOrigin.GENERATED
                if requirement.kind == DocumentKind.GENERATED
                else DocOrigin.UPLOADED
            ),
            status=int(ProcedureDocumentStatus.MISSING),
            kind=int(requirement.kind),
            required=requirement.required,
            requirement_code=requirement.code,
            condition_json=condition,
            id_member=requirement.id_member,
        )
        session.add(piece)
        await session.flush()
        await _journal(
            session,
            piece,
            to_status=int(ProcedureDocumentStatus.MISSING),
            actor=actor,
            birth=True,
        )
        created.append(piece)
    for leftover in existing.values():
        if leftover.required and leftover.requirement_code is not None:
            leftover.required = False
    await session.flush()
    return created


async def mark_generated_stale(
    session: AsyncSession, dossier: DossierModel, *, actor: str = ENGINE_ACTOR
) -> list[DocumentModel]:
    """A new change outdates every generated piece that was ready."""
    stale = []
    for piece in await pieces_of(session, dossier):
        if (
            piece.kind == int(DocumentKind.GENERATED)
            and piece.status == int(ProcedureDocumentStatus.READY)
            and piece.current_version_id is not None
        ):
            await _journal(
                session,
                piece,
                to_status=int(ProcedureDocumentStatus.STALE),
                actor=actor,
                context={"reason": "new_change"},
            )
            stale.append(piece)
    return stale


async def pieces_complete(session: AsyncSession, dossier: DossierModel) -> bool:
    """Every required piece the community supplies is there. A received piece
    comes after the sending and never holds a draft back."""
    return all(
        piece.status in _PIECE_THERE
        for piece in await pieces_of(session, dossier)
        if piece.required and piece.kind != int(DocumentKind.RECEIVED)
    )


async def settle_readiness(
    session: AsyncSession, ctx: ProcedureContext, dossier: DossierModel, *, day: datetime.date
) -> bool:
    """Draft -> ready when the pieces are complete, ready -> draft when they no
    longer are, by the catalogue's automatic edges. True when it moved."""
    complete = await pieces_complete(session, dossier)
    if dossier.status == int(ProcedureStatus.DRAFT) and complete:
        return await take_automatic_edge(
            session, ctx, dossier, ProcedureStatus.READY, day=day, context={"reason": "complete"}
        )
    if dossier.status == int(ProcedureStatus.READY) and not complete:
        return await take_automatic_edge(
            session,
            ctx,
            dossier,
            ProcedureStatus.DRAFT,
            day=day,
            context={"reason": "incomplete"},
        )
    return False


async def supply_piece(
    session: AsyncSession,
    ctx: ProcedureContext,
    dossier: DossierModel,
    piece: DocumentModel,
    *,
    status: ProcedureDocumentStatus,
    day: datetime.date,
    actor: str = ENGINE_ACTOR,
    context: dict[str, Any] | None = None,
) -> bool:
    """A piece got a version that makes it ``status`` (ready, signed): journal
    it, then let readiness follow. Returns whether the procedure moved."""
    if piece.status != int(status):
        await _journal(session, piece, to_status=int(status), actor=actor, context=context)
    moved = await settle_readiness(session, ctx, dossier, day=day)
    await refresh_next_action(session, ctx, dossier)
    return moved
