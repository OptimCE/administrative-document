"""Repairing what the engine left behind before the draft-removal fix.

The old code left two kinds of rows:

1. **A deferred change stranded on a procedure that is no longer open.** A
   deferral may only wait on an open draft (DRAFT or READY); the old code
   cancelled drafts a deferred change still waited on (a compensation, an
   exclusion, a refused addition, the end of the operation).
2. **A phantom removal beside a deferred addition**, both dated the same day,
   in an open draft: the old code filed the take-back of a deferred addition
   beside it instead of undoing it.

``diagnose`` reads them for one community and says, for each, what the
engine's own paths do with it; ``repair`` does it (the caller commits, then
syncs the procedures returned, as everywhere). Both are idempotent: a row
repaired is no longer listed, so a second run finds nothing to do. What only
a person can decide (a row followed by a later change of the same meter, a
key whose operation has ended) is listed and left alone.

What each row becomes, the CRM being the reference (the meter's records in
the operation on the change's own date):

- stranded addition, the meter (key) there: refiled into its family's open
  draft (``engine.filing.refile_change``, as sending or cancelling releases
  a deferral); not there on its day but entering on a later one (moved, the
  new day skipped by the old code): refiled on that day; gone: excluded
  (``stranded_deferred``);
- stranded removal, the meter gone: refiled; back since: excluded;
- stranded on a draft the end of its operation cancelled: an addition is
  excluded (``operation_ended``); a removal is excluded, and when the end is
  already in force, the removal the end would have filed is filed on it and
  written to the core (``finish_ended``), so the meter ends the day before
  the end's effect date like the others;
- phantom pair followed by a later change of the same meter: left for a
  person, like a stranded row (``_later``);
- phantom pair, the meter in the operation on the pair's day: the removal is
  excluded; not then but on a later day (the entry moved, the old code took
  it back and skipped the new day): the removal is excluded and the deferred
  entry stays deferred, on the day the CRM has now (``moved_by_repair``); the
  meter gone and the GRD never told of it: both are excluded; gone and the
  GRD had it (the last move it heard of is an entry): the deferred addition
  is excluded, the removal stays.
"""

from __future__ import annotations

import dataclasses
import datetime
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from engine import effects
from engine.contracts import PluginRegistry, plugin_for
from engine.events import BRUSSELS
from engine.filing import (
    RegionOf,
    cancel_if_emptied,
    content_changed,
    context_of_procedure,
    recompute,
    refile_change,
)
from engine.lifecycle import LifecycleError
from engine.steps import OPEN
from ports.core_effects import CoreEffectsPort
from ports.crm_engine import EngineCrmRead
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
    ProcedureDefinitionModel,
    StatusEventModel,
)

REPAIR_ACTOR = "system:repair"

_METER_ADDITIONS = ("meter_added", "installation_added")
_ADDITIONS = (*_METER_ADDITIONS, "key_changed")
_REMOVALS = ("meter_removed", "installation_removed")
_MOVES = (*_ADDITIONS, *_REMOVALS)

# A core row the GRD knows of (a row "to notify" is only the annexe's).
_KNOWN = [
    int(RegulatoryStatus.PENDING_GRD),
    int(RegulatoryStatus.PENDING_REGULATOR),
    int(RegulatoryStatus.AUTHORIZED),
    int(RegulatoryStatus.ACTIVE),
]

# What ``diagnose`` decides for a row.
REFILE = "refile"
EXCLUDE = "exclude"
EXCLUDE_BOTH = "exclude_both"
EXCLUDE_ADDITION = "exclude_addition"
END = "end"  # excluded, and the removal the end would have filed, filed on it
MOVE = "move"  # the phantom removal excluded, the deferred entry kept on the CRM's day
PERSON = "person"  # left alone: for a person to decide


@dataclass(frozen=True)
class Finding:
    query: str  # "stranded" or "phantom"
    change: int  # the stranded change, or the phantom removal
    kind: str
    subject_ref: str
    id_sharing_operation: int | None
    id_dossier: int | None
    action: str
    why: str
    partner: int | None = None  # the deferred addition of a phantom pair
    end: int | None = None  # the procedure that ended the operation
    moved_to: datetime.date | None = None  # the day the CRM now has the entry on

    def line(self) -> str:
        pair = f" with deferred addition {self.partner}" if self.partner else ""
        moved = f" on {self.moved_to.isoformat()}" if self.moved_to else ""
        return (
            f"{self.query} change {self.change} ({self.kind} {self.subject_ref}, operation "
            f"{self.id_sharing_operation}, procedure {self.id_dossier}){pair}: "
            f"{self.action}{moved} ({self.why})"
        )


@dataclass
class Repaired:
    """What ``repair`` did. ``to_sync``: the procedures whose badges must be
    brought in line after the commit (``engine.effects.sync``); ``ended``:
    the end procedures holding a removal filed by the repair, to finish once
    committed (``finish_ended``)."""

    findings: list[Finding] = field(default_factory=list)
    to_sync: set[int] = field(default_factory=set)
    ended: set[int] = field(default_factory=set)


def _day(value: Any) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


# -- reading ------------------------------------------------------------------------


async def communities(local: AsyncSession) -> list[int]:
    """Every community holding a row of either query, or a removal the repair
    filed on an end and did not finish."""
    stranded = await local.scalars(
        select(ChangeModel.id_community)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.status == int(ChangeStatus.DEFERRED),
            (DossierModel.id.is_(None)) | DossierModel.status.not_in(OPEN),
        )
        .distinct()
    )
    found = {int(c) for c in stranded}
    for id_community in await local.scalars(
        select(ChangeModel.id_community)
        .where(
            ChangeModel.status == int(ChangeStatus.DEFERRED),
            ChangeModel.kind.in_(_METER_ADDITIONS),
        )
        .distinct()
    ):
        found.add(int(id_community))
    for id_community in await local.scalars(
        select(ChangeModel.id_community)
        .where(
            ChangeModel.status == int(ChangeStatus.ATTACHED),
            ChangeModel.payload_json.op("?")("repair"),
        )
        .distinct()
    ):
        found.add(int(id_community))
    return sorted(found)


async def _closed_because(local: AsyncSession, dossier: DossierModel | None) -> dict[str, Any]:
    if dossier is None:
        return {}
    context = await local.scalar(
        select(StatusEventModel.context_json)
        .where(
            StatusEventModel.id_community == dossier.id_community,
            StatusEventModel.subject_type == int(SubjectType.DOSSIER),
            StatusEventModel.subject_id == dossier.id,
        )
        .order_by(StatusEventModel.id.desc())
        .limit(1)
    )
    return dict(context or {})


async def _later(local: AsyncSession, change: ChangeModel) -> bool:
    """Has anything been filed about the same subject since? What a baseline
    asks about it is not."""
    found = await local.scalar(
        select(ChangeModel.id)
        .where(
            ChangeModel.id_community == change.id_community,
            ChangeModel.id_sharing_operation.is_not_distinct_from(change.id_sharing_operation),
            ChangeModel.subject_type == change.subject_type,
            ChangeModel.subject_ref == change.subject_ref,
            ChangeModel.kind.in_(_MOVES),
            ChangeModel.id > change.id,
            ChangeModel.status != int(ChangeStatus.PENDING),
        )
        .limit(1)
    )
    return found is not None


async def _present(crm: EngineCrmRead, change: ChangeModel, *, today: datetime.date) -> bool | None:
    """Is the CRM as the change says, on its own day? None: nothing to read."""
    operation = change.id_sharing_operation
    if operation is None:
        return None
    on = _day((change.payload_json or {}).get("effective_date")) or today
    if change.subject_type == int(ChangeSubjectType.KEY):
        key = await crm.current_key(change.id_community, operation, on=on)
        there = key is not None and str(key) == change.subject_ref
    else:
        there = change.subject_ref in await crm.meters_in_operation(
            change.id_community, operation, [change.subject_ref], on=on
        )
    return there if change.kind in _ADDITIONS else not there


async def _grd_had_it(local: AsyncSession, crm: EngineCrmRead, addition: ChangeModel) -> bool:
    """Does the GRD hold the meter in that operation as ``addition`` was
    filed? The last move before it that the GRD heard of decides: an
    addition sent or in force, yes; a removal sent or in force, no (the
    phantom would remove it twice). With none, a row of the core pending,
    authorised or active for it."""
    last = (
        await local.execute(
            select(ChangeModel.kind, ChangeModel.status, DossierModel.status)
            .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
            .where(
                ChangeModel.id_community == addition.id_community,
                ChangeModel.id_sharing_operation == addition.id_sharing_operation,
                ChangeModel.subject_type == addition.subject_type,
                ChangeModel.subject_ref == addition.subject_ref,
                ChangeModel.kind.in_(_MOVES),
                ChangeModel.id < addition.id,
                (ChangeModel.status == int(ChangeStatus.APPLIED))
                | (
                    (ChangeModel.status == int(ChangeStatus.ATTACHED))
                    & (DossierModel.status == int(ProcedureStatus.SENT))
                ),
            )
            .order_by(ChangeModel.id.desc())
            .limit(1)
        )
    ).first()
    if last is not None:
        return last[0] in _ADDITIONS
    return any(
        e.id_sharing_operation == addition.id_sharing_operation
        and e.subject_type == addition.subject_type
        and e.subject_ref == addition.subject_ref
        for e in await crm.episodes(addition.id_community, statuses=_KNOWN)
    )


async def diagnose(
    local: AsyncSession, crm: EngineCrmRead, id_community: int, *, today: datetime.date
) -> list[Finding]:
    """The rows of both queries for one community, each with what the repair
    does with it. Reads only."""
    findings = []
    rows = await local.execute(
        select(ChangeModel, DossierModel)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.status == int(ChangeStatus.DEFERRED),
            (DossierModel.id.is_(None)) | DossierModel.status.not_in(OPEN),
        )
        .order_by(ChangeModel.id)
    )
    for change, holder in rows.tuples():
        closed = await _closed_because(local, holder)

        def found(action: str, why: str, end: int | None = None, c: ChangeModel = change) -> None:
            findings.append(
                Finding(
                    query="stranded",
                    change=c.id,
                    kind=c.kind,
                    subject_ref=c.subject_ref,
                    id_sharing_operation=c.id_sharing_operation,
                    id_dossier=c.id_dossier,
                    action=action,
                    why=why,
                    end=end,
                )
            )

        if holder is None:
            found(PERSON, "no procedure: nothing to refile it from")
            continue
        if await _later(local, change):
            found(PERSON, "the subject has a later change: compare it with the CRM by hand")
            continue
        if closed.get("reason") == "operation_ended":
            end = closed.get("procedure")
            if change.kind in _ADDITIONS:
                found(EXCLUDE, "operation ended: never notified, nothing to notify")
            elif change.subject_type != int(ChangeSubjectType.METER):
                found(PERSON, "operation ended: not a meter")
            else:
                found(END, "operation ended: the meter ends with the others", int(end or 0))
            continue
        present = await _present(crm, change, today=today)
        later = (
            await _entering_after(crm, change)
            if present is False and change.kind in _METER_ADDITIONS
            else None
        )
        if present is None:
            found(PERSON, "no operation: nothing to compare with")
        elif present:
            found(REFILE, "the CRM still says so: never notified")
        elif later is not None:
            findings.append(
                Finding(
                    query="stranded",
                    change=change.id,
                    kind=change.kind,
                    subject_ref=change.subject_ref,
                    id_sharing_operation=change.id_sharing_operation,
                    id_dossier=change.id_dossier,
                    action=REFILE,
                    why="moved in the CRM since (its new day skipped): never notified",
                    moved_to=later,
                )
            )
        else:
            found(EXCLUDE, "taken back in the CRM since: nothing to notify")

    pairs = await local.execute(
        select(ChangeModel, DossierModel)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.kind.in_(_REMOVALS),
            ChangeModel.status == int(ChangeStatus.ATTACHED),
            DossierModel.status.in_(OPEN),
        )
        .order_by(ChangeModel.id)
    )
    for removal, _holder in pairs.tuples():
        addition: ChangeModel | None = await local.scalar(
            select(ChangeModel)
            .where(
                ChangeModel.id_community == id_community,
                ChangeModel.id_dossier == removal.id_dossier,
                ChangeModel.id_sharing_operation == removal.id_sharing_operation,
                ChangeModel.subject_ref == removal.subject_ref,
                ChangeModel.kind.in_(_METER_ADDITIONS),
                ChangeModel.status == int(ChangeStatus.DEFERRED),
                ChangeModel.id < removal.id,
            )
            .order_by(ChangeModel.id.desc())
            .limit(1)
        )
        if addition is None:
            continue
        day = (removal.payload_json or {}).get("effective_date")
        if (
            not day
            or str(day)[:10] != str((addition.payload_json or {}).get("effective_date"))[:10]
        ):
            continue  # two dates: two moves the new code files on purpose
        there = not await _present(crm, removal, today=today)
        later = None if there else await _entering_after(crm, addition)
        if await _later(local, removal):
            # A move filed after the pair reads the meter as the pair left it:
            # undoing either half under it would contradict what it answers.
            action, why = PERSON, "the meter has a later change: compare it with the CRM by hand"
        elif there:
            action, why = EXCLUDE, "the meter is in the operation: the removal is a phantom"
        elif later is not None:
            # The entry was moved to a later day (or its record deleted and
            # added again): the old code took it back here and skipped the new
            # day. The deferred entry stays, on the day the CRM has now.
            action, why = MOVE, "the CRM has the meter from a later day: the entry moved there"
        elif await _grd_had_it(local, crm, addition):
            action, why = EXCLUDE_ADDITION, "gone, and the GRD had it: the removal is real"
        else:
            action, why = EXCLUDE_BOTH, "gone, and the GRD never had it"
        findings.append(
            Finding(
                query="phantom",
                change=removal.id,
                kind=removal.kind,
                subject_ref=removal.subject_ref,
                id_sharing_operation=removal.id_sharing_operation,
                id_dossier=removal.id_dossier,
                action=action,
                why=why,
                partner=addition.id,
                moved_to=later,
            )
        )
    return findings


async def _entering_after(crm: EngineCrmRead, change: ChangeModel) -> datetime.date | None:
    """The day after its own one the CRM has the meter enter the operation,
    if it does: the entry moved there."""
    on = _day((change.payload_json or {}).get("effective_date"))
    if on is None or change.id_sharing_operation is None:
        return None
    day = await crm.entering_on(
        change.id_community, change.id_sharing_operation, change.subject_ref, since=on
    )
    return day if day is not None and day > on else None


# -- writing --------------------------------------------------------------------------


def _move_to(change: ChangeModel, day: datetime.date, *, at: datetime.datetime) -> None:
    """What the old code skipped: the entry announced again on ``day``."""
    payload = dict(change.payload_json or {})
    change.payload_json = {
        **payload,
        "effective_date": day.isoformat(),
        "moved_by_repair": {
            "from": payload.get("effective_date"),
            "to": day.isoformat(),
            "at": at.isoformat(),
        },
    }


def _exclude(change: ChangeModel, reason: str, *, at: datetime.datetime) -> None:
    change.status = int(ChangeStatus.EXCLUDED)
    change.payload_json = {
        **(change.payload_json or {}),
        "excluded": {"reason": reason, "by": REPAIR_ACTOR, "at": at.isoformat()},
    }


async def repair(
    local: AsyncSession,
    crm: EngineCrmRead,
    registry: PluginRegistry,
    id_community: int,
    *,
    today: datetime.date,
    region_of: RegionOf,
    now: datetime.datetime | None = None,
) -> Repaired:
    """Do what ``diagnose`` says, in the caller's transaction (which commits),
    through the engine's paths. Then: ``finish_ended`` for ``ended``, and
    ``engine.effects.sync`` for ``to_sync``."""
    now = now or datetime.datetime.now(datetime.UTC)
    done = Repaired(findings=await diagnose(local, crm, id_community, today=today))
    for finding in done.findings:
        change = await local.get(ChangeModel, finding.change)
        if change is None or change.id_community != id_community or finding.action == PERSON:
            continue
        holder = await local.get(DossierModel, change.id_dossier) if change.id_dossier else None
        plugin = plugin_for(registry, holder.regulator) if holder is not None else None
        if finding.action == REFILE:
            if plugin is None:
                continue
            if finding.moved_to is not None:
                _move_to(change, finding.moved_to, at=now)
            try:
                draft = await refile_change(local, plugin, change, day=today, region_of=region_of)
            except LifecycleError:
                # No version of its procedure in force: left for a person.
                done.findings[done.findings.index(finding)] = dataclasses.replace(
                    finding, action=PERSON, why="its procedure has no version in force"
                )
                continue
            change.payload_json = {
                **(change.payload_json or {}),
                "refiled_by_repair": {"from": finding.id_dossier, "at": now.isoformat()},
            }
            done.to_sync.update({draft.id, *([finding.id_dossier] if finding.id_dossier else [])})
        elif finding.query == "stranded" and finding.action == EXCLUDE:
            reason = "operation_ended" if "operation ended" in finding.why else "stranded_deferred"
            _exclude(change, reason, at=now)
            if finding.id_dossier:
                done.to_sync.add(finding.id_dossier)
        elif finding.action == END:
            _exclude(change, "operation_ended", at=now)
            if finding.id_dossier:
                done.to_sync.add(finding.id_dossier)
            end = await local.get(DossierModel, finding.end) if finding.end else None
            if (
                end is None
                or end.id_community != id_community
                or end.status != int(ProcedureStatus.IN_FORCE)
                or end.effective_date is None
            ):
                continue  # the end is not in force yet: going in force ends the meter
            code = await local.scalar(
                select(ProcedureDefinitionModel.code).where(
                    ProcedureDefinitionModel.id == end.id_procedure_definition
                )
            )
            if code is None:
                continue
            local.add(
                ChangeModel(
                    id_community=id_community,
                    id_sharing_operation=change.id_sharing_operation,
                    kind="meter_removed",
                    subject_type=change.subject_type,
                    subject_ref=change.subject_ref,
                    payload_json={
                        "ean": change.subject_ref,
                        "reason": "operation_ended",
                        "repair": {"stranded": change.id},
                    },
                    source_event_id=None,
                    procedure_code=str(code),
                    status=int(ChangeStatus.ATTACHED),
                    id_dossier=end.id,
                    detected_at=now,
                )
            )
            done.ended.add(end.id)
        elif finding.query == "phantom" and holder is not None and plugin is not None:
            partner = await local.get(ChangeModel, finding.partner) if finding.partner else None
            ctx = await context_of_procedure(local, plugin, holder)
            if finding.action in (EXCLUDE, EXCLUDE_BOTH, MOVE):
                _exclude(change, "taken_back", at=now)
            if finding.action == MOVE and partner is not None and finding.moved_to:
                _move_to(partner, finding.moved_to, at=now)
            if finding.action in (EXCLUDE_ADDITION, EXCLUDE_BOTH) and partner is not None:
                _exclude(partner, "taken_back", at=now)
            await local.flush()
            if finding.action != EXCLUDE_ADDITION:
                await content_changed(local, ctx, holder, today)
            if not await cancel_if_emptied(local, ctx, holder, today):
                await recompute(local, ctx, holder)
            done.to_sync.add(holder.id)
    await local.flush()
    return done


async def finish_ended(
    local: AsyncSession,
    crm_session: AsyncSession,
    crm: EngineCrmRead,
    effects_port: CoreEffectsPort,
    registry: PluginRegistry,
    id_community: int,
    end_id: int,
    *,
    now: datetime.datetime,
) -> bool:
    """Write to the core, then mark applied, the removals the repair filed on
    an end already in force: what ``effects.go_in_force`` does for the
    removals the end files (the pins committed, the core, then the changes).
    Returns whether the core took them; a refusal leaves them attached, for
    the next run."""
    end = await local.get(DossierModel, end_id)
    if end is None or end.id_community != id_community or end.effective_date is None:
        return False
    writes = await effects.plan(
        local,
        crm,
        registry,
        id_community,
        [end.id],
        overrides={end.id: effects.StepOverride(str(end.step), end.effective_date)},
        on=max(end.effective_date, now.astimezone(BRUSSELS).date()),
    )
    await local.commit()
    try:
        await effects.push(
            crm_session,
            effects_port,
            id_community,
            writes,
            audit_payload={"reason": "operation_ended", "repair": True, "dossier": end_id},
        )
    except Exception:
        await local.rollback()
        return False
    for change in await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == id_community,
            ChangeModel.id_dossier == end_id,
            ChangeModel.status == int(ChangeStatus.ATTACHED),
            ChangeModel.payload_json.op("?")("repair"),
        )
    ):
        change.status = int(ChangeStatus.APPLIED)
    await local.commit()
    return True


async def unfinished_ends(local: AsyncSession, id_community: int) -> list[int]:
    """End procedures holding a removal the repair filed and did not write to
    the core yet (a core down between the two commits): ``finish_ended``
    completes them."""
    ids = await local.scalars(
        select(ChangeModel.id_dossier)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            and_(
                ChangeModel.status == int(ChangeStatus.ATTACHED),
                ChangeModel.payload_json.op("?")("repair"),
            ),
            DossierModel.status == int(ProcedureStatus.IN_FORCE),
        )
        .distinct()
    )
    return sorted(int(i) for i in ids if i is not None)


def report(findings: Sequence[Finding]) -> list[str]:
    return [f.line() for f in findings]
