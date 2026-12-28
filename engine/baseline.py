"""The baseline: what the GRD and the regulator already know when tracking starts.

Spec, "Première activation : l'état de départ" and "Réactivation". The events
before the module was switched on were never filed, so the annexe does not
know the authorised state. When a period opens for a community whose
regulator has a plugin, ``ensure_baseline`` photographs its operations,
current meters and approved keys, and opens the plugin's baseline procedure
(``purpose: baseline``): the dashboard's one task until it is confirmed.

- **First activation**: every meter and key is listed, ``present``. For each the
  admin says ``active`` (the default, with its effective date if known),
  ``not_notified`` (a change in a draft) or ``in_progress`` (already sent,
  with its sending date: a procedure in step "sent"). A meter the CRM still
  has waiting (for the GRD or the manager) is listed too, with its CRM status
  and ``not_notified`` by default; called ``active``, it needs the date it
  became active, which the core's alignment then writes into the CRM's own
  status (one status per meter, 2026-11-01).
- **Reactivation**: only the difference with what is still known (the core's
  episodes, the changes already filed) is listed: ``added`` (the same three
  choices, ``not_notified`` by default) or ``removed`` (``ended`` when the GRD
  already took it out, else ``not_notified`` or ``in_progress``).
- **Procedures asked** (phase 4): a procedure whose trigger always lands before
  the module can be on (``asked_at_baseline``: the creation's notification, an
  operation's authorisation) is asked about at first activation, once for a
  community procedure and once per operation for an operation one: ``active``
  (already done, the default when the community or the operation has an
  active meter), ``not_notified`` (its draft opens, and takes the operation's
  meters said not notified when it absorbs them) or ``in_progress`` (born
  sent, with the operation's meters in progress, on its date).
- Nothing to list: confirmed at once, no task.
- **Never answered** before the module went off: the next period takes the
  same procedure up, its photo taken again. One task, about the meters as they
  are now. A meter the CRM has is proposed ``not_notified`` while the GRD, by
  what it has when the proposal is read, has it out (``as_proposed``).

A meter the photo lists is a step of that meter from then on, which the answer
settles (``engine.photo``): the core's events do not wait for it. Said in force,
it is older than all the annexe filed of the meter; but a meter that is back,
which the GRD had been told was out, is in force from the day it came back
(``_mark_the_back``, ``_back_in_force``).

Confirmation spans two databases, in the order of decision Q3: the core's
episodes first (``episode_writes``, applied by ``ports.core_effects``), then
the local record (``record_confirmation``), then the episodes'
``regulatory_ref`` (``driving_refs``). Each is idempotent, so a replay after
a crash between two of them completes the rest. The caller commits each.
"""

from __future__ import annotations

import dataclasses
import datetime
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from engine import photo as found
from engine import reconcile as retold
from engine.catalogue import Catalogue, CatalogueEntry, ProcedureDefinition
from engine.contracts import REMOVAL_KINDS, RegulatorPlugin
from engine.effects import effect_day
from engine.events import BRUSSELS, DetectedChange
from engine.filing import RegionOf, file_change, placements, recompute
from engine.lifecycle import (
    ENGINE_ACTOR,
    LifecycleError,
    context_for,
    open_procedure,
    path_to,
    take_automatic_edge,
)
from engine.steps import (
    LIVE_STATUSES,
    METER_ADDITIONS,
    OPEN,
    PHOTO_DAY,
    Step,
    correction_of,
    in_on,
    moves,
    steps_of,
)
from ports.core_effects import EpisodeWrite
from ports.crm_engine import TRACKED_STATUSES, CommunityPhoto, EngineCrmRead, Episode, PhotoKey
from shared.const import (
    ChangeStatus,
    ChangeSubjectType,
    OpenedBy,
    ProcedureStatus,
    RegulatoryStatus,
)
from shared.models.local_models import ChangeModel, DossierModel, ModuleActivationModel

_METER = int(ChangeSubjectType.METER)
_KEY = int(ChangeSubjectType.KEY)
_OPERATION = int(ChangeSubjectType.OPERATION)
_COMMUNITY = int(ChangeSubjectType.COMMUNITY)
_CRM_ACTIVE = 1  # meter_data.status; 3 and 4 are waiting
#: On a baseline: its photo is one nobody answered, taken again.
_TAKEN_AGAIN = "taken_again"
#: On a step still asked about: when the photo found the meter there, the GRD had
#: it out, by an exit it was told before. The step is its comeback.
_IS_BACK = "is_back"

_ADD_KINDS = ("meter_added", "installation_added", "key_changed")


class ItemChange(StrEnum):
    PRESENT = "present"  # first activation: there now
    ADDED = "added"  # reactivation: appeared while the module was off
    REMOVED = "removed"  # reactivation: gone while the module was off


class Choice(StrEnum):
    ACTIVE = "active"
    NOT_NOTIFIED = "not_notified"
    IN_PROGRESS = "in_progress"
    ENDED = "ended"


CHOICES: dict[ItemChange, tuple[Choice, ...]] = {
    ItemChange.PRESENT: (Choice.ACTIVE, Choice.NOT_NOTIFIED, Choice.IN_PROGRESS),
    ItemChange.ADDED: (Choice.ACTIVE, Choice.NOT_NOTIFIED, Choice.IN_PROGRESS),
    ItemChange.REMOVED: (Choice.ENDED, Choice.NOT_NOTIFIED, Choice.IN_PROGRESS),
}
DEFAULT: dict[ItemChange, Choice] = {
    ItemChange.PRESENT: Choice.ACTIVE,
    # What changed while the module was off was notified by nobody until the
    # admin says otherwise: filing it is the choice that cannot under-notify.
    ItemChange.ADDED: Choice.NOT_NOTIFIED,
    ItemChange.REMOVED: Choice.NOT_NOTIFIED,
}

# The effect each choice writes in the core.
_STATUS: dict[tuple[ItemChange, Choice], RegulatoryStatus] = {
    (ItemChange.PRESENT, Choice.ACTIVE): RegulatoryStatus.ACTIVE,
    (ItemChange.PRESENT, Choice.NOT_NOTIFIED): RegulatoryStatus.TO_NOTIFY,
    (ItemChange.PRESENT, Choice.IN_PROGRESS): RegulatoryStatus.PENDING_GRD,
    (ItemChange.ADDED, Choice.ACTIVE): RegulatoryStatus.ACTIVE,
    (ItemChange.ADDED, Choice.NOT_NOTIFIED): RegulatoryStatus.TO_NOTIFY,
    (ItemChange.ADDED, Choice.IN_PROGRESS): RegulatoryStatus.PENDING_GRD,
    (ItemChange.REMOVED, Choice.ENDED): RegulatoryStatus.ENDED,
    (ItemChange.REMOVED, Choice.NOT_NOTIFIED): RegulatoryStatus.LEAVING,
    (ItemChange.REMOVED, Choice.IN_PROGRESS): RegulatoryStatus.LEAVING,
}


class BaselineError(Exception):
    """A confirmation that does not fit the baseline it confirms."""


@dataclass(frozen=True)
class ChoiceIn:
    key: str
    choice: Choice
    effective_date: datetime.date | None = None
    sent_date: datetime.date | None = None


@dataclass(frozen=True)
class Decision:
    item: Mapping[str, Any]
    choice: Choice
    effective_date: datetime.date | None
    sent_date: datetime.date | None

    @property
    def change(self) -> ItemChange:
        return ItemChange(self.item["change"])

    @property
    def asked(self) -> bool:
        """A procedure the baseline asks about, not a subject the core tracks."""
        return "procedure_code" in self.item


def _kind(item: Mapping[str, Any]) -> str:
    if "procedure_code" in item:
        return str(item["ask_kind"])
    if item["change"] == ItemChange.REMOVED:
        return "meter_removed"
    return "meter_added" if item["subject_type"] == _METER else "key_changed"


def item_key(subject_type: int, id_sharing_operation: int, subject_ref: str) -> str:
    return f"{subject_type}:{id_sharing_operation}:{subject_ref}"


def ask_key(procedure_code: str, id_sharing_operation: int | None) -> str:
    return f"ask:{procedure_code}:{id_sharing_operation or 0}"


def brussels_today(now: datetime.datetime) -> datetime.date:
    return now.astimezone(BRUSSELS).date()


# -- the photo ----------------------------------------------------------------


def _iso(day: datetime.date | None) -> str | None:
    return day.isoformat() if day else None


def _meter_default(change: ItemChange, crm_status: int) -> Choice:
    # A meter the CRM still has waiting was not active for the GRD: filing it
    # is the choice that cannot under-notify, as for what changed while off.
    if change == ItemChange.PRESENT and crm_status != _CRM_ACTIVE:
        return Choice.NOT_NOTIFIED
    return DEFAULT[change]


def _meter_items(photo: CommunityPhoto, change: ItemChange, keep) -> list[dict[str, Any]]:
    return [
        {
            "key": item_key(_METER, m.id_sharing_operation, m.ean),
            "subject_type": _METER,
            "subject_ref": m.ean,
            "id_sharing_operation": m.id_sharing_operation,
            "operation_name": photo.operations.get(m.id_sharing_operation),
            "change": str(change),
            "default": str(_meter_default(change, m.status)),
            "crm_status": m.status,
            "id_member": m.id_member,
            "grd": m.grd,
            "injection_status": m.injection_status,
            "start_date": _iso(m.start_date),
            PHOTO_DAY: _iso(m.since),
        }
        for m in photo.meters
        if keep(_METER, m.id_sharing_operation, m.ean)
    ]


def _key_items(photo: CommunityPhoto, change: ItemChange, keep) -> list[dict[str, Any]]:
    return [
        {
            "key": item_key(_KEY, k.id_sharing_operation, str(k.id_key)),
            "subject_type": _KEY,
            "subject_ref": str(k.id_key),
            "id_sharing_operation": k.id_sharing_operation,
            "operation_name": photo.operations.get(k.id_sharing_operation),
            "change": str(change),
            "default": str(DEFAULT[change]),
            "label": k.name,
            "start_date": _iso(k.start_date),
        }
        for k in photo.keys
        if keep(_KEY, k.id_sharing_operation, str(k.id_key))
    ]


def _ask_items(
    catalogue: Catalogue, photo: CommunityPhoto, *, id_community: int, on: datetime.date
) -> list[dict[str, Any]]:
    """The procedures the baseline asks about: one per operation for an
    operation procedure, one for a community procedure. Already done by
    default where a meter is active (the GRD lets nothing run unauthorised),
    not notified otherwise: the choice that cannot under-notify."""
    active_operations = {m.id_sharing_operation for m in photo.meters if m.status == _CRM_ACTIVE}
    items: list[dict[str, Any]] = []
    for entry in catalogue.asked_at_baseline(on):
        definition = entry.definition
        scopes: list[int | None] = (
            [*sorted(photo.operations)] if definition.scope == "operation" else [None]
        )
        for operation in scopes:
            done = bool(active_operations) if operation is None else operation in active_operations
            items.append(
                {
                    "key": ask_key(definition.code, operation),
                    "subject_type": _COMMUNITY if operation is None else _OPERATION,
                    "subject_ref": str(id_community if operation is None else operation),
                    "id_sharing_operation": operation,
                    "operation_name": photo.operations.get(operation) if operation else None,
                    "change": str(ItemChange.PRESENT),
                    "default": str(Choice.ACTIVE if done else Choice.NOT_NOTIFIED),
                    "procedure_code": definition.code,
                    "procedure_labels": dict(definition.labels),
                    "ask_kind": definition.handles_change_kinds[0],
                }
            )
    return items


def _subject_of(episode: Episode) -> tuple[int, int, str]:
    return episode.subject_type, episode.id_sharing_operation, episode.subject_ref


def _present_in(baseline: Mapping[str, Any] | None) -> set[tuple[int, int, str]]:
    """The meters this photo asks about as being there."""
    return {
        (_METER, int(i["id_sharing_operation"]), str(i["subject_ref"]))
        for i in (baseline or {}).get("items", ())
        if found.is_meter(i) and i["change"] != ItemChange.REMOVED
    }


def _first_items(photo: CommunityPhoto, filed: set[tuple[int, int, str]]) -> list[dict[str, Any]]:
    """``filed``: what a live procedure already adds."""

    def unknown(*subject: Any) -> bool:
        return subject not in filed

    return _meter_items(photo, ItemChange.PRESENT, unknown) + _key_items(
        photo, ItemChange.PRESENT, unknown
    )


def _difference(
    photo: CommunityPhoto,
    episodes: Sequence[Episode],
    filed: set[tuple[int, int, str]],
    left: Mapping[tuple[int, str], datetime.date],
) -> list[dict[str, Any]]:
    """``left``: the first day each of these meters was out, by the CRM."""
    known = {_subject_of(e) for e in episodes} | filed

    def unknown(subject_type: int, operation: int, ref: str) -> bool:
        return (subject_type, operation, ref) not in known

    return (
        _meter_items(photo, ItemChange.ADDED, unknown)
        + _key_items(photo, ItemChange.ADDED, unknown)
        + _gone_items(photo, episodes, left)
    )


def _gone_items(
    photo: CommunityPhoto,
    episodes: Sequence[Episode],
    left: Mapping[tuple[int, str], datetime.date],
) -> list[dict[str, Any]]:
    """The meters of these rows the photo does not show."""
    present = {(_METER, m.id_sharing_operation, m.ean) for m in photo.meters}
    # One item per meter, whatever the number of its stays: the one in progress.
    rows: dict[tuple[int, int, str], Episode] = {}
    for e in episodes:
        subject = _subject_of(e)
        if subject not in rows or e.regulatory_status == RegulatoryStatus.ACTIVE:
            rows[subject] = e
    return [
        {
            "key": item_key(e.subject_type, e.id_sharing_operation, e.subject_ref),
            "subject_type": e.subject_type,
            "subject_ref": e.subject_ref,
            "id_sharing_operation": e.id_sharing_operation,
            "operation_name": photo.operations.get(e.id_sharing_operation),
            "change": str(ItemChange.REMOVED),
            "default": str(DEFAULT[ItemChange.REMOVED]),
            "episode_id": e.id,
            "episode_origin": e.id_dossier_origin,
            "episode_no": e.episode_no,
            "valid_from": _iso(e.valid_from),
            PHOTO_DAY: _iso(left.get((e.id_sharing_operation, e.subject_ref))),
        }
        for subject, e in rows.items()
        if e.subject_type == _METER and subject not in present
    ]


async def _known_episodes(
    local: AsyncSession, crm: EngineCrmRead, id_community: int, *, on: datetime.date
) -> tuple[list[Episode], list[Episode]]:
    """What the core has of the community: its tracked rows; and the meters
    that read leaving, their exit still to come, planned or with the GRD: it
    has them, and so does the photo. Only while the CRM has that very exit:
    taken back or moved unseen, the annexe's steps say no more where the meter
    is, and it is asked about. So is one the photo shows once that day has
    come: it is back, and nobody told the GRD."""
    leaving = int(RegulatoryStatus.LEAVING)
    held = await crm.episodes(id_community, statuses=[*map(int, TRACKED_STATUSES), leaving])
    tracked, to_leave = [], []
    for e in held:
        if e.regulatory_status != leaving:
            tracked.append(e)
            continue
        steps = await steps_of(local, id_community, e.id_sharing_operation, e.subject_ref)
        carried = moves([s for s in steps if s.carried])
        last = max(carried, key=lambda s: (s.day, s.id), default=None)
        meter = (id_community, e.id_sharing_operation, e.subject_ref)
        out = await crm.leaving_on(*meter, since=on)
        if last and out and not last.enters and last.day == out.isoformat():
            to_leave.append(e)
    return tracked, to_leave


async def _filed_subjects(local: AsyncSession, id_community: int) -> set[tuple[int, int, str]]:
    """Subjects whose addition a live procedure carries (deferred included).
    One applied is in the core's episodes; one refused, lapsed or cancelled
    carries nothing, so it is listed again."""
    rows = await local.execute(
        select(ChangeModel.subject_type, ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
        .outerjoin(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            or_(
                and_(
                    ChangeModel.status == int(ChangeStatus.ATTACHED),
                    DossierModel.status.in_(LIVE_STATUSES),
                ),
                ChangeModel.status == int(ChangeStatus.DEFERRED),
            ),
            ChangeModel.kind.in_(_ADD_KINDS),
            ChangeModel.id_sharing_operation.is_not(None),
        )
    )
    return {(int(t), int(o), str(r)) for t, o, r in rows.tuples() if o is not None}


async def _asks_filed(local: AsyncSession, id_community: int) -> set[tuple[str, int | None]]:
    """(kind, operation) of what the procedures the baseline asks about open
    for, where one is live already, or in force."""
    rows = await local.execute(
        select(ChangeModel.kind, ChangeModel.id_sharing_operation)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_type.in_((_COMMUNITY, _OPERATION)),
            or_(
                ChangeModel.status == int(ChangeStatus.APPLIED),
                and_(
                    ChangeModel.status.in_(
                        (int(ChangeStatus.ATTACHED), int(ChangeStatus.DEFERRED))
                    ),
                    DossierModel.status.in_(LIVE_STATUSES),
                ),
            ),
        )
    )
    return {(str(kind), operation) for kind, operation in rows.tuples()}


async def _unanswered(
    local: AsyncSession, plugin: RegulatorPlugin, id_community: int, family: str
) -> tuple[DossierModel, ModuleActivationModel] | None:
    """The baseline nobody answered: its procedure, still open, and the period
    that asked it last. An earlier one left it, or this one's photo was taken by
    a version that wrote no step with it."""
    dossier = await local.scalar(
        select(DossierModel).where(
            DossierModel.id_community == id_community,
            DossierModel.regulator == plugin.code,
            DossierModel.family == family,
            DossierModel.status.in_(OPEN),
        )
    )
    if dossier is None:
        return None
    asked_then = await local.scalar(
        select(ModuleActivationModel)
        .where(
            ModuleActivationModel.id_community == id_community,
            ModuleActivationModel.baseline_json["id_dossier"].as_integer() == dossier.id,
        )
        .order_by(ModuleActivationModel.id.desc())
        .limit(1)
    )
    if asked_then is None:
        raise LifecycleError(f"baseline procedure {dossier.id} is no period's")
    return dossier, asked_then


async def _confirmed_before(local: AsyncSession, period: ModuleActivationModel) -> bool:
    earlier = await local.scalar(
        select(ModuleActivationModel.id).where(
            ModuleActivationModel.id_community == period.id_community,
            ModuleActivationModel.id != period.id,
            ModuleActivationModel.baseline_confirmed_at.is_not(None),
        )
    )
    return earlier is not None


async def ensure_baseline(
    local: AsyncSession,
    crm: EngineCrmRead,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    *,
    now: datetime.datetime,
    region_of: RegionOf,
) -> dict[str, Any]:
    """The period's baseline, photographed and opened if it is not yet, its
    meters' steps written (``engine.photo``)."""
    taken = period.baseline_json
    if taken is not None and (
        period.baseline_confirmed_at is not None or await found.written(local, taken)
    ):
        return dict(taken)
    today = brussels_today(now)
    entry = plugin.catalogue().baseline(today)
    if entry is None:
        raise LifecycleError(f"{plugin.code} declares no baseline procedure")

    photo = await crm.community_photo(period.id_community, on=today)
    unanswered = await _unanswered(local, plugin, period.id_community, entry.definition.family)
    # What a procedure adds already, or added, is not asked about, unless it was before.
    filed = await _filed_subjects(local, period.id_community)
    again = await _confirmed_before(local, period)
    episodes: list[Episode] = []
    unseen: list[retold.Unseen] = []
    keys: list[PhotoKey] = []
    if again or unanswered is not None:
        episodes, to_leave = await _known_episodes(local, crm, period.id_community, on=today)
        filed |= {_subject_of(e) for e in [*to_leave, *(() if again else episodes)]}
        # What the CRM changed of the annexe's plans while the module was off:
        # told as crm-backend would have, once the photo is written.
        unseen = await retold.unseen_steps(
            local, crm, period.id_community, today=today, asked=not again
        )
        keys = await retold.unseen_keys(local, crm, period.id_community, today=today)
    if unanswered is not None:
        filed -= {
            (c.subject_type, int(c.id_sharing_operation or 0), c.subject_ref)
            for c in (await found.asked_steps(local, unanswered[0].id)).values()
            if c.kind not in REMOVAL_KINDS  # found gone, and back: the GRD has it
        }
    if again:
        kind = "reactivation"
        tracked = [e.subject_ref for e in episodes if e.subject_type == _METER]
        items = _difference(
            photo,
            episodes,
            filed,
            await crm.left(period.id_community, tracked, on=today),
        )
        # The annexe knows what the GRD is told of those: nothing to ask.
        told = {(_METER, u.operation, u.ean) for u in unseen if u.placed}
        items = [
            i
            for i in items
            if (i["subject_type"], i["id_sharing_operation"], i["subject_ref"]) not in told
        ]
    else:
        kind = "first"
        items = _ask_items(plugin.catalogue(), photo, id_community=period.id_community, on=today)
        if unanswered is not None:  # what was filed meanwhile is not asked about
            opened = await _asks_filed(local, period.id_community)
            items = [i for i in items if (i["ask_kind"], i["id_sharing_operation"]) not in opened]
        items += _first_items(photo, filed if unanswered is not None else set())
        # In force since that photo, and gone while the module was off.
        asked_there = _present_in(unanswered[1].baseline_json) if unanswered else set()
        gone = [
            e
            for e in episodes
            if e.regulatory_status == RegulatoryStatus.ACTIVE and _subject_of(e) not in asked_there
        ]
        refs = [e.subject_ref for e in gone if e.subject_type == _METER]
        items += _gone_items(photo, gone, await crm.left(period.id_community, refs, on=today))

    ctx = await context_for(local, plugin, entry.definition.code, entry.definition.version)
    taken_up = found.TakenUp(items)
    if unanswered is not None:
        dossier, before = unanswered
        then = before.baseline_json or {}
        left: Mapping[tuple[int, str], datetime.date] = {}
        if not await found.written(local, then):
            left = await crm.left(
                period.id_community,
                [i["subject_ref"] for i in then["items"] if i["change"] == ItemChange.REMOVED],
                on=datetime.date.fromisoformat(then["on"]),
            )
        taken_up = await found.carry_over(
            local, period, dossier, before, items, on=today, left=left
        )
        items = taken_up.items
    else:
        region = region_of(plugin.code)
        if region is None:
            raise LifecycleError(f"regulator {plugin.code} has no region in regulators.json")
        dossier = await open_procedure(
            local,
            ctx,
            id_community=period.id_community,
            id_sharing_operation=None,
            region=int(region),
            variant=None,
            opened_by=OpenedBy.SYSTEM,
            day=today,
            context={"reason": "baseline", "period": period.id},
        )
    baseline: dict[str, Any] = {
        "taken_at": now.isoformat(),
        "on": today.isoformat(),
        "kind": kind,
        "regulator": plugin.code,
        "id_dossier": dossier.id,
        "items": items,
    }
    if unanswered is not None:
        baseline[_TAKEN_AGAIN] = True
    period.baseline_json = baseline
    if not items:
        await take_automatic_edge(
            local, ctx, dossier, ProcedureStatus.IN_FORCE, day=today, context={"reason": "empty"}
        )
        period.baseline_confirmed_at = now
        period.confirmed_by = ENGINE_ACTOR
        period.baseline_json = {**baseline, "confirmation": {}}
    await found.write(
        local,
        crm,
        period,
        dossier,
        [
            (item, _change_of(item, period.id))
            for item in items
            if found.is_meter(item) and item["key"] not in taken_up.written
        ],
        since=taken_up.since,
        taken_back=taken_up.taken_back,
        code=entry.definition.code,
        now=now,
        day=today,
    )
    for item in items:
        if (new_day := taken_up.untold.get(item["key"])) is not None:
            back = taken_up.taken_back[item["key"]]
            await _tell_new_day(
                local, plugin, period, item, new_day, back, now=now, region_of=region_of
            )
    if unseen or keys:
        touched = await retold.tell(
            local, crm, plugin, period, unseen, keys, now=now, region_of=region_of
        )
        period.baseline_json = {**(period.baseline_json or {}), retold.RETOLD: touched}
    await _mark_the_back(local, period.id_community, dossier.id, on=today)
    await local.flush()
    return dict(period.baseline_json)


async def _tell_new_day(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    item: Mapping[str, Any],
    new_day: str,
    back: ChangeModel,
    *,
    now: datetime.datetime,
    region_of: RegionOf,
) -> None:
    """The entry the CRM moved, an older version having filed its take-back
    ``back`` alone (the new day passed for known already): told alone, the GRD
    would take out a meter that stays."""
    change = _change_of(item, period.id)
    payload = {k: v for k, v in change.payload.items() if k not in ("baseline", PHOTO_DAY)}
    said = {
        "effective_date": new_day,
        "reason": "configuration",
        "correction_id": correction_of(back.payload_json or {}),
    }
    change = dataclasses.replace(change, payload={**payload, **said})
    day = brussels_today(now)
    for entry, filed in await placements(
        local, plugin.catalogue(), change, id_community=period.id_community, day=day
    ):
        await file_change(
            local,
            plugin,
            entry,
            filed,
            id_community=period.id_community,
            day=day,
            at=now,
            source_event_id=None,
            region_of=region_of,
            context={"reason": "baseline", "period": period.id},
        )


async def _mark_the_back(
    local: AsyncSession, id_community: int, dossier_id: int, *, on: datetime.date
) -> None:
    """``_IS_BACK`` on the photo's steps: what the GRD has when it is taken says
    it, not what it is sent before the answer."""
    told = await _told_about(local, id_community)
    for step in (await found.asked_steps(local, dossier_id)).values():
        subject = (step.id_sharing_operation, step.subject_ref)
        if step.kind in REMOVAL_KINDS or subject not in told:
            continue
        payload = {k: v for k, v in (step.payload_json or {}).items() if k != _IS_BACK}
        if _told_out(await steps_of(local, id_community, *subject), on=on):
            payload[_IS_BACK] = True
        step.payload_json = payload


async def _told_about(local: AsyncSession, id_community: int) -> set[tuple[int | None, str]]:
    """The meters, as (operation, EAN), the GRD may have been told something of."""
    rows = await local.execute(
        select(ChangeModel.id_sharing_operation, ChangeModel.subject_ref)
        .where(
            ChangeModel.id_community == id_community,
            ChangeModel.subject_type == _METER,
            ChangeModel.status.in_((int(ChangeStatus.ATTACHED), int(ChangeStatus.APPLIED))),
        )
        .distinct()
    )
    return set(rows.tuples())


async def as_proposed(
    local: AsyncSession, period: ModuleActivationModel, *, now: datetime.datetime
) -> dict[str, Any]:
    """The period's baseline, with the answers proposed now. Its photo taken
    again, a meter the CRM has may be out for the GRD: « in force », confirmed
    unread, would leave it out."""
    baseline = dict(period.baseline_json or {})
    if _TAKEN_AGAIN not in baseline or period.baseline_confirmed_at is not None:
        return baseline
    told = await _told_about(local, period.id_community)
    items = []
    for item in baseline["items"]:
        subject = (item["id_sharing_operation"], item["subject_ref"])
        if found.is_meter(item) and subject in told:
            steps = await steps_of(local, period.id_community, *subject)
            if _told_out(steps, on=brussels_today(now)):
                item = {**item, "default": str(Choice.NOT_NOTIFIED)}
        items.append(item)
    return {**baseline, "items": items}


def _told_out(steps: Sequence[Step], *, on: datetime.date) -> bool:
    """Does the GRD have the meter out that day, by what it received of it from
    before the stay the photo asks about? What came after ends that stay, or
    follows it: the answer leaves it as it is. With no question to go by, what
    was proposed stays: the page is the only way to answer."""
    asks = next((s for s in steps if s.asked), None)
    if asks is None:
        return False
    told = [s for s in steps if s.held and (s.id < asks.id or "" < s.day < asks.day)]
    return in_on(on.isoformat(), told, told) is False


def asked(baseline: Mapping[str, Any], kind: str, operation: int | None) -> bool:
    """Did this period's baseline ask about the procedure a change of this kind
    opens, for this operation? Its answer covers the change: an event in flight
    when the photo was taken files nothing more."""
    return any(
        item.get("ask_kind") == kind and item.get("id_sharing_operation") == operation
        for item in baseline.get("items", ())
    )


def photographed(baseline: Mapping[str, Any], subject_type: int, operation: int, ref: str) -> bool:
    """Is this subject on the baseline as there (present or added)? While the
    baseline awaits confirmation, an addition of it is already covered."""
    key = item_key(subject_type, operation, ref)
    return any(
        item["key"] == key and item["change"] != ItemChange.REMOVED
        for item in baseline.get("items", ())
    )


# -- confirming ---------------------------------------------------------------


def resolve(baseline: Mapping[str, Any], submitted: Sequence[ChoiceIn]) -> list[Decision]:
    """One decision per item: the admin's, or the item's default."""
    items = {item["key"]: item for item in baseline.get("items", ())}
    given: dict[str, ChoiceIn] = {}
    for choice in submitted:
        if choice.key not in items:
            raise BaselineError(f"{choice.key} is not on the baseline")
        if choice.key in given:
            raise BaselineError(f"{choice.key} is chosen twice")
        change = ItemChange(items[choice.key]["change"])
        if choice.choice not in CHOICES[change]:
            raise BaselineError(f"{choice.key} is {change}: {choice.choice} is not an option")
        if choice.choice == Choice.IN_PROGRESS and choice.sent_date is None:
            raise BaselineError(f"{choice.key}: in progress needs the date it was sent")
        if (
            choice.choice == Choice.ACTIVE
            and choice.effective_date is None
            and items[choice.key].get("crm_status", _CRM_ACTIVE) != _CRM_ACTIVE
        ):
            raise BaselineError(
                f"{choice.key}: the CRM has it waiting; active needs the date it became active"
            )
        given[choice.key] = choice
    decisions = []
    for key, item in items.items():
        picked = given.get(key)
        decisions.append(
            Decision(
                item=item,
                choice=picked.choice if picked else Choice(item["default"]),
                effective_date=picked.effective_date if picked else None,
                sent_date=picked.sent_date if picked else None,
            )
        )
    return decisions


def episode_writes(
    baseline: Mapping[str, Any],
    decisions: Sequence[Decision],
    *,
    today: datetime.date,
    left: Mapping[tuple[int, str], Left] | None = None,
    sent: Mapping[tuple[int, str], datetime.date | None] | None = None,
) -> list[EpisodeWrite]:
    """The core's side of the confirmation, in absolute values. New episodes
    originate in the baseline procedure; a removal moves the episode that
    already exists. ``left`` (``left_since_photo``): a meter said active whose
    removal was sent since the photo was taken is written leaving; one whose
    removal went in force, ended on its last day (leaving until then if that
    day is still to come): never active, and never in the way of its comeback,
    pending or in force. ``sent`` (``sent_since_photo``): a meter in progress
    the GRD was sent more about has a row already, for what was sent last; its
    own is written with that one's (``engine.effects.sync``). One said ended
    without a date had left before what is in force since."""
    left, sent = left or {}, sent or {}
    origin = int(baseline["id_dossier"])
    writes = []
    for decision in decisions:
        if decision.asked:
            continue  # a procedure, not a subject the core tracks
        item = decision.item
        status = _STATUS[(decision.change, decision.choice)]
        subject = (int(item["id_sharing_operation"]), str(item["subject_ref"]))
        if decision.change == ItemChange.REMOVED:
            valid_from = item.get("valid_from")
            until = today
            if (since := sent.get(subject)) is not None:
                until = min(today, since - datetime.timedelta(days=1))
            writes.append(
                EpisodeWrite(
                    id_sharing_operation=int(item["id_sharing_operation"]),
                    subject_type=int(item["subject_type"]),
                    subject_ref=str(item["subject_ref"]),
                    id_dossier_origin=int(item["episode_origin"]),
                    regulatory_status=status,
                    valid_from=datetime.date.fromisoformat(valid_from) if valid_from else None,
                    valid_to=(decision.effective_date or until)
                    if status == RegulatoryStatus.ENDED
                    else None,
                    regulatory_ref=str(origin),
                    episode_id=int(item["episode_id"]),
                    episode_no=int(item.get("episode_no") or 1),
                )
            )
            continue
        if decision.choice == Choice.IN_PROGRESS and found.is_meter(item) and subject in sent:
            continue
        valid_from = decision.effective_date if decision.choice == Choice.ACTIVE else None
        valid_to = None
        gone = left.get(subject)
        if (
            decision.choice == Choice.ACTIVE
            and int(item["subject_type"]) == _METER
            and gone is not None
        ):
            last = gone.last_day
            if last is not None and valid_from is not None and last < valid_from:
                status = RegulatoryStatus.WITHDRAWN
            elif not gone.in_force or last is None or last >= today:
                # Sent, or in force ahead of its own day: leaving (its removal
                # pins this row and ends it on its day).
                status, valid_to = RegulatoryStatus.LEAVING, last
            else:
                status, valid_to = RegulatoryStatus.ENDED, last
        writes.append(
            EpisodeWrite(
                id_sharing_operation=int(item["id_sharing_operation"]),
                subject_type=int(item["subject_type"]),
                subject_ref=str(item["subject_ref"]),
                id_dossier_origin=origin,
                regulatory_status=status,
                valid_from=valid_from,
                valid_to=valid_to,
                regulatory_ref=str(origin),
            )
        )
    return writes


@dataclass(frozen=True)
class Left:
    """A meter's exit since the photo: its last day in (None while the sent
    exit's effect date is not known), and whether it is in force."""

    last_day: datetime.date | None
    in_force: bool


async def left_since_photo(
    local: AsyncSession, period: ModuleActivationModel
) -> dict[tuple[int, str], Left]:
    """{(operation, EAN): its exit} for each meter whose removal was sent or
    went in force since the period opened, before its baseline was
    confirmed: the photo is older than that exit, so a meter it shows there
    and the admin calls active is leaving, or has left. The first removal
    counts: a comeback after it has its own row (which may be pending
    already, and must not meet an active row of the meter)."""
    left: dict[tuple[int, str], Left] = {}
    for change, effective in await _since_photo(local, period):
        key = (int(change.id_sharing_operation or 0), change.subject_ref)
        if key in left or change.kind not in REMOVAL_KINDS:
            continue
        in_force = change.status == int(ChangeStatus.APPLIED)
        day = _took_effect(change, effective) if in_force else effect_day(change, effective)
        if in_force and day is None:
            continue
        last = day - datetime.timedelta(days=1) if day is not None else None
        left[key] = Left(last, in_force)
    return left


async def sent_since_photo(
    local: AsyncSession, period: ModuleActivationModel
) -> dict[tuple[int, str], datetime.date | None]:
    """{(operation, EAN): the first day any of it took effect, if one did} for
    each meter the GRD was sent something about since the photo."""
    days: dict[tuple[int, str], list[datetime.date]] = {}
    for change, effective in await _since_photo(local, period):
        since = days.setdefault((int(change.id_sharing_operation or 0), change.subject_ref), [])
        in_force = change.status == int(ChangeStatus.APPLIED)
        if in_force and (day := _took_effect(change, effective)) is not None:
            since.append(day)
    return {subject: min(since, default=None) for subject, since in days.items()}


def _took_effect(change: ChangeModel, effective: datetime.date | None) -> datetime.date | None:
    marked = (change.payload_json or {}).get("effect_day")
    return datetime.date.fromisoformat(str(marked)[:10]) if marked else effective


async def _since_photo(
    local: AsyncSession, period: ModuleActivationModel
) -> list[tuple[ChangeModel, datetime.date | None]]:
    """The entries and exits sent since the photo, or in force, in order, with
    their procedure's effect date: those after the step it wrote of the meter,
    or said after it (that of an older version's photo was written later)."""
    photo = int((period.baseline_json or {}).get("id_dossier") or 0)
    asked = aliased(ChangeModel)
    after_the_photo = exists().where(
        asked.id_dossier == photo,
        asked.status == int(ChangeStatus.PENDING),
        asked.id_sharing_operation == ChangeModel.id_sharing_operation,
        asked.subject_ref == ChangeModel.subject_ref,
        or_(asked.id < ChangeModel.id, asked.detected_at < ChangeModel.detected_at),
    )
    rows = await local.execute(
        select(ChangeModel, DossierModel.effective_date)
        .join(DossierModel, DossierModel.id == ChangeModel.id_dossier)
        .where(
            ChangeModel.id_community == period.id_community,
            DossierModel.id_community == period.id_community,
            ChangeModel.subject_type == _METER,
            ChangeModel.kind.in_([*METER_ADDITIONS, *REMOVAL_KINDS]),
            ChangeModel.id_dossier != photo,  # the baseline's own record
            (ChangeModel.status == int(ChangeStatus.APPLIED))
            | (
                (ChangeModel.status == int(ChangeStatus.ATTACHED))
                & (DossierModel.status == int(ProcedureStatus.SENT))
            ),
            ChangeModel.id_sharing_operation.is_not(None),
            after_the_photo,
        )
        .order_by(ChangeModel.id)
    )
    return list(rows.tuples())


def _change_of(item: Mapping[str, Any], period_id: int) -> DetectedChange:
    operation = item.get("id_sharing_operation")
    return DetectedChange(
        kind=_kind(item),
        subject_type=ChangeSubjectType(int(item["subject_type"])),
        subject_ref=str(item["subject_ref"]),
        id_sharing_operation=int(operation) if operation is not None else None,
        payload={
            **{
                k: v
                for k, v in item.items()
                if k not in ("key", "change", "default", "procedure_labels")
            },
            "baseline": {"period": period_id, "item": item["key"]},
            "effective_date": None,
        },
    )


def _detected(decision: Decision, period_id: int) -> DetectedChange:
    change = _change_of(decision.item, period_id)
    payload = {**change.payload, "effective_date": _iso(decision.effective_date)}
    return dataclasses.replace(change, payload=payload)


async def as_corrected(
    local: AsyncSession, baseline: Mapping[str, Any], decisions: Sequence[Decision]
) -> list[Decision]:
    """The decisions, a meter said active since the day the CRM put right after
    the photo (``engine.known_entry``): the day the photo showed, given back or
    left out, is as old as the photo. One that is back (``_IS_BACK``), said
    active with no day: since the one the photo found it on."""
    steps = await found.asked_steps(local, int(baseline["id_dossier"]))
    answered = []
    for decision in decisions:
        step = steps.get(decision.item["key"])
        payload = (step.payload_json or {}) if step is not None else {}
        day = payload.get(found.KNOWN_DAY) or (payload.get(_IS_BACK) and payload.get(PHOTO_DAY))
        given = _iso(decision.effective_date)
        if (
            day
            and decision.choice == Choice.ACTIVE
            and given in (None, decision.item.get(PHOTO_DAY), decision.item.get("start_date"))
        ):
            since = datetime.date.fromisoformat(day)
            decision = dataclasses.replace(decision, effective_date=since)
        answered.append(decision)
    return answered


async def record_confirmation(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    decisions: Sequence[Decision],
    *,
    actor: str,
    now: datetime.datetime,
    region_of: RegionOf,
) -> list[int]:
    """The annexe's side: the changes, their procedures, the baseline in force.
    Returns the procedures whose badges are to be brought in line in the core
    (``photo.settle``)."""
    baseline = dict(period.baseline_json or {})
    today = brussels_today(now)
    catalogue = plugin.catalogue()
    baseline_dossier = await local.get(DossierModel, int(baseline["id_dossier"]))
    if baseline_dossier is None:
        raise LifecycleError(f"baseline procedure {baseline['id_dossier']} is gone")
    baseline_entry = catalogue.baseline(today)
    if baseline_entry is None:
        raise LifecycleError(f"{plugin.code} declares no baseline procedure")

    # The procedures asked about go first: a draft or a sent request opened for
    # an operation takes the meters filed after it (absorbs_change_kinds).
    ordered = sorted(decisions, key=lambda d: not d.asked)
    opening = {
        d.item.get("id_sharing_operation"): d
        for d in ordered
        if d.asked
        and d.choice == Choice.IN_PROGRESS
        and _definition(catalogue, str(d.item["procedure_code"]), today).absorbs_change_kinds
    }
    steps = await found.asked_steps(local, baseline_dossier.id)
    context = {"reason": "baseline", "period": period.id}
    sent: dict[tuple[int, str, datetime.date], list[Decision]] = defaultdict(list)
    for decision in ordered:
        change = _detected(decision, period.id)
        step = steps.get(decision.item["key"])
        if step is not None:
            payload = dict(step.payload_json or {})
            is_back = payload.pop(_IS_BACK, False)
            step.payload_json = payload | {"effective_date": change.payload["effective_date"]}
            if decision.choice in (Choice.ACTIVE, Choice.ENDED):
                step.status = int(ChangeStatus.APPLIED)
                if is_back and decision.effective_date is not None:
                    _back_in_force(step, decision.effective_date, today)
                continue
        if step is not None and decision.choice == Choice.NOT_NOTIFIED:
            await found.file(local, plugin, step, day=today, region_of=region_of, context=context)
            continue
        if decision.choice in (Choice.ACTIVE, Choice.ENDED):
            local.add(
                ChangeModel(
                    id_community=period.id_community,
                    id_sharing_operation=change.id_sharing_operation,
                    kind=change.kind,
                    subject_type=int(change.subject_type),
                    subject_ref=change.subject_ref,
                    payload_json=dict(change.payload),
                    source_event_id=None,
                    procedure_code=baseline_entry.definition.code,
                    status=int(ChangeStatus.APPLIED),
                    id_dossier=baseline_dossier.id,
                    detected_at=now,
                )
            )
            continue
        if decision.asked:
            code = str(decision.item["procedure_code"])
            targets = [(_entry(catalogue, code, today), change)]
        else:
            targets = await placements(
                local, catalogue, change, id_community=period.id_community, day=today
            )
        if not targets:
            raise LifecycleError(f"{plugin.code} files no {change.kind}: cannot record it")
        if decision.choice == Choice.NOT_NOTIFIED:
            for entry, placed in targets:
                await file_change(
                    local,
                    plugin,
                    entry,
                    placed,
                    id_community=period.id_community,
                    day=today,
                    at=now,
                    source_event_id=None,
                    region_of=region_of,
                    context=context,
                )
            continue
        if decision.sent_date is None:  # resolve() refuses it; kept for the type
            raise BaselineError(f"{decision.item['key']}: in progress needs its sending date")
        code, sent_date = targets[0][0].definition.code, decision.sent_date
        request = opening.get(change.id_sharing_operation)
        if (
            not decision.asked
            and request is not None
            and request.sent_date is not None
            and change.kind
            in _definition(
                catalogue, str(request.item["procedure_code"]), today
            ).absorbs_change_kinds
        ):
            # Sent with the operation's authorisation request: in it, on its date.
            code, sent_date = str(request.item["procedure_code"]), request.sent_date
        sent[(int(change.id_sharing_operation or 0), code, sent_date)].append(decision)

    for (operation, code, sent_date), group in sorted(sent.items()):
        await _already_sent(
            local,
            plugin,
            period,
            code,
            operation,
            sent_date,
            group,
            steps,
            actor=actor,
            now=now,
            region_of=region_of,
        )
    to_sync = await found.settle(local, plugin, list(steps.values()), day=today)

    ctx = await context_for(
        local, plugin, baseline_entry.definition.code, baseline_entry.definition.version
    )
    await take_automatic_edge(
        local,
        ctx,
        baseline_dossier,
        ProcedureStatus.IN_FORCE,
        day=today,
        context={"reason": "confirmed"},
    )
    period.baseline_confirmed_at = now
    period.confirmed_by = actor
    period.baseline_json = {
        **baseline,
        "confirmation": {
            d.item["key"]: {
                "choice": str(d.choice),
                "effective_date": _iso(d.effective_date),
                "sent_date": _iso(d.sent_date),
            }
            for d in decisions
        },
    }
    await local.flush()
    return to_sync


def _back_in_force(step: ChangeModel, since: datetime.date, today: datetime.date) -> None:
    """The GRD has the meter that is back (``_IS_BACK``) ``since``. What the
    baseline records of its photo is older than any event (``photo.recorded``);
    this follows the exit before it, in force on a day of its own, as an entry
    any procedure put in force: of the photo's record, it loses the marker."""
    payload = dict(step.payload_json or {})
    payload["answered"] = payload.pop("baseline")
    payload["effect_day"] = since.isoformat()
    if since > today:
        payload["late_effect"] = since.isoformat()
    step.payload_json = payload


def _entry(catalogue: Catalogue, code: str, day: datetime.date) -> CatalogueEntry:
    entry = catalogue.in_force(code, day)
    if entry is None:
        raise LifecycleError(f"{catalogue.regulator} has no {code} in force on {day}")
    return entry


def _definition(catalogue: Catalogue, code: str, day: datetime.date) -> ProcedureDefinition:
    return _entry(catalogue, code, day).definition


async def _already_sent(
    local: AsyncSession,
    plugin: RegulatorPlugin,
    period: ModuleActivationModel,
    code: str,
    operation: int,
    sent_date: datetime.date,
    group: Sequence[Decision],
    steps: Mapping[str, ChangeModel],
    *,
    actor: str,
    now: datetime.datetime,
    region_of: RegionOf,
) -> None:
    """One procedure in its "sent" step for what was already sent together."""
    entry = plugin.catalogue().in_force(code, sent_date) or plugin.catalogue().in_force(
        code, brussels_today(now)
    )
    if entry is None:
        raise LifecycleError(f"{plugin.code} has no {code} in force on {sent_date}")
    definition = entry.definition
    changes = [_detected(d, period.id) for d in group]
    ctx = await context_for(local, plugin, definition.code, definition.version)
    region = region_of(plugin.code)
    if region is None:
        raise LifecycleError(f"regulator {plugin.code} has no region in regulators.json")
    variant = plugin.variant(definition, [c.fact() for c in changes])
    path = path_to(definition, definition.initial_step, ProcedureStatus.SENT, variant)
    if not path:
        raise LifecycleError(f"{definition.code} has no way to a sent step")
    dossier = await open_procedure(
        local,
        ctx,
        id_community=period.id_community,
        id_sharing_operation=operation if definition.scope == "operation" else None,
        region=int(region),
        variant=variant,
        opened_by=OpenedBy.USER,
        day=sent_date,
        actor=actor,
        context={"reason": "baseline", "period": period.id, "sent_on": sent_date.isoformat()},
        step=path[-1],
    )
    for decision, change in zip(group, changes, strict=True):
        step = steps.get(decision.item["key"])
        if step is not None:
            step.id_dossier, step.procedure_code = dossier.id, definition.code
            step.status = int(ChangeStatus.ATTACHED)
            continue
        local.add(
            ChangeModel(
                id_community=period.id_community,
                id_sharing_operation=dossier.id_sharing_operation,
                kind=change.kind,
                subject_type=int(change.subject_type),
                subject_ref=change.subject_ref,
                payload_json=dict(change.payload),
                source_event_id=None,
                procedure_code=definition.code,
                status=int(ChangeStatus.ATTACHED),
                id_dossier=dossier.id,
                detected_at=now,
            )
        )
    await local.flush()
    await recompute(local, ctx, dossier)
    sent_at = datetime.datetime.combine(sent_date, datetime.time(), BRUSSELS)
    dossier.frozen_at = sent_at
    dossier.submitted_at = sent_at
    await local.flush()


async def driving_refs(
    local: AsyncSession, period: ModuleActivationModel
) -> list[tuple[int, int, str, str]]:
    """(origin, subject type, subject ref, procedure id) for each new episode
    whose status a procedure other than the baseline now drives."""
    baseline = period.baseline_json or {}
    origin = int(baseline.get("id_dossier") or 0)
    if not origin:
        return []
    rows = await local.scalars(
        select(ChangeModel).where(
            ChangeModel.id_community == period.id_community,
            ChangeModel.source_event_id.is_(None),
            ChangeModel.status == int(ChangeStatus.ATTACHED),
            ChangeModel.kind.in_(_ADD_KINDS),
        )
    )
    refs = []
    for change in rows:
        marker = (change.payload_json or {}).get("baseline") or {}
        if marker.get("period") == period.id and change.id_dossier is not None:
            refs.append((origin, change.subject_type, change.subject_ref, str(change.id_dossier)))
    return refs
