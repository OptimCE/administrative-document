"""The ``/admin`` use cases, and the order their commits happen in.

The engine works in the caller's transactions; this is the caller. The
baseline confirmation is the one place where the order across the two
databases matters (decision Q3), so it is spelt out here:

1. the photo and the baseline procedure, if this is the first look (local);
2. the episodes in the core, audited in the same transaction (CRM);
3. the confirmation: changes, their procedures, the baseline in force (local);
4. the episodes pointed at the procedures that now drive them (CRM);
5. the badges of the meters something was filed about since the photo, as
   after an event (``effects.sync``: a failure is the daily job's to mend).

A crash between two steps leaves the next call to do the rest: step 2 writes
absolute values keyed by (procedure, subject), step 3 runs only while the
period is unconfirmed, step 4 changes only what differs. From 2 to 3 the
community's events wait (the lock of ``reconcile_activation``): what is decided
of a meter is decided on the steps it had when it was read.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from domain.regions import region_for_regulator
from engine.activation import reconcile_activation
from engine.baseline import (
    CHOICES,
    ChoiceIn,
    ItemChange,
    as_corrected,
    as_proposed,
    brussels_today,
    driving_refs,
    ensure_baseline,
    episode_writes,
    left_since_photo,
    record_confirmation,
    resolve,
    sent_since_photo,
)
from engine.contracts import PluginRegistry, RegulatorPlugin, plugin_for
from engine.effects import sync
from engine.filing import RegionOf
from engine.reconcile import just_told
from ports.core_effects import CoreEffectsPort
from ports.crm_engine import CommunityModuleState, EngineCrmRead
from shared.models.local_models import ModuleActivationModel


class ModuleInactiveError(Exception):
    """The module is not active for this community."""


class AdminService:
    def __init__(
        self,
        *,
        local_session: AsyncSession,
        crm_session: AsyncSession,
        crm_read: EngineCrmRead,
        effects: CoreEffectsPort,
        registry: PluginRegistry,
        region_of: RegionOf = region_for_regulator,
    ) -> None:
        self._local = local_session
        self._crm = crm_session
        self._crm_read = crm_read
        self._effects = effects
        self._registry = registry
        self._region_of = region_of

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC)

    async def _period(
        self, id_community: int, now: datetime.datetime
    ) -> tuple[CommunityModuleState, ModuleActivationModel, RegulatorPlugin | None]:
        state = await self._crm_read.module_state(id_community)
        period = await reconcile_activation(self._local, id_community, state, now=now)
        if period is None:
            await self._local.commit()
            raise ModuleInactiveError(str(id_community))
        return state, period, plugin_for(self._registry, state.regulator)

    async def baseline(self, id_community: int) -> dict[str, Any]:
        now = self._now()
        state, period, plugin = await self._period(id_community, now)
        if plugin is None:
            await self._local.commit()
            return {"status": "not_supported", "regulator": state.regulator}
        taken = period.baseline_json
        await ensure_baseline(
            self._local, self._crm_read, plugin, period, now=now, region_of=self._region_of
        )
        told = just_told(period, taken)
        baseline = await as_proposed(self._local, period, now=now)
        await self._local.commit()
        if told:  # what the photo told of the module off
            await sync(
                self._local,
                self._crm,
                self._crm_read,
                self._effects,
                self._registry,
                id_community,
                told,
                now=now,
            )
        return _view(period, baseline)

    async def confirm_baseline(
        self, id_community: int, choices: Sequence[ChoiceIn], *, actor: str
    ) -> dict[str, Any]:
        """Raises ``BaselineError`` (choices that do not fit) and
        ``EffectConflictError`` (the core refused), both before anything is
        confirmed."""
        now = self._now()
        state, period, plugin = await self._period(id_community, now)
        if plugin is None:
            await self._local.commit()
            return {"status": "not_supported", "regulator": state.regulator}
        taken = period.baseline_json
        await ensure_baseline(
            self._local, self._crm_read, plugin, period, now=now, region_of=self._region_of
        )
        told = just_told(period, taken)
        await self._local.commit()

        touched: list[int] = [*told]
        _state, period, _plugin = await self._period(id_community, now)
        await self._local.refresh(period)
        await ensure_baseline(
            self._local, self._crm_read, plugin, period, now=now, region_of=self._region_of
        )
        if period.baseline_confirmed_at is None:
            baseline = await as_proposed(self._local, period, now=now)
            decisions = await as_corrected(self._local, baseline, resolve(baseline, choices))
            writes = episode_writes(
                baseline,
                decisions,
                today=brussels_today(now),
                left=await left_since_photo(self._local, period),
                sent=await sent_since_photo(self._local, period),
            )
            try:
                await self._effects.apply(
                    id_community,
                    writes,
                    audit_payload={
                        "reason": "baseline",
                        "period": period.id,
                        "id_dossier": baseline["id_dossier"],
                    },
                )
                await self._crm.commit()
            except Exception:
                await self._crm.rollback()
                raise
            touched = await record_confirmation(
                self._local,
                plugin,
                period,
                decisions,
                actor=actor,
                now=now,
                region_of=self._region_of,
            )
            await self._local.commit()

        refs = await driving_refs(self._local, period)
        if refs:
            await self._effects.set_refs(id_community, refs)
            await self._crm.commit()
        view = _view(period, period.baseline_json or {})
        await sync(
            self._local,
            self._crm,
            self._crm_read,
            self._effects,
            self._registry,
            id_community,
            touched,
            now=now,
        )
        return view


_SUBJECTS = {1: "meter", 2: "key"}


def _view(period: ModuleActivationModel, baseline: Mapping[str, Any]) -> dict[str, Any]:
    confirmation = baseline.get("confirmation") or {}
    items = []
    for item in baseline.get("items", ()):
        change = ItemChange(item["change"])
        chosen = confirmation.get(item["key"]) or {}
        items.append(
            {
                "key": item["key"],
                "subject_type": _SUBJECTS.get(item["subject_type"], "procedure"),
                "subject_ref": item["subject_ref"],
                "id_sharing_operation": item["id_sharing_operation"],
                "operation_name": item.get("operation_name"),
                "change": str(change),
                "choices": [str(c) for c in CHOICES[change]],
                "default_choice": item["default"],
                "label": item.get("label"),
                "id_member": item.get("id_member"),
                "grd": item.get("grd"),
                "injection_status": item.get("injection_status"),
                "start_date": item.get("start_date"),
                "crm_status": item.get("crm_status"),
                "procedure_code": item.get("procedure_code"),
                "procedure_labels": item.get("procedure_labels"),
                "chosen": chosen.get("choice"),
                "effective_date": chosen.get("effective_date"),
                "sent_date": chosen.get("sent_date"),
            }
        )
    return {
        "status": "confirmed" if period.baseline_confirmed_at else "pending",
        "regulator": baseline.get("regulator"),
        "kind": baseline.get("kind"),
        "taken_at": baseline.get("taken_at"),
        "confirmed_at": period.baseline_confirmed_at,
        "confirmed_by": period.confirmed_by,
        "id_dossier": baseline.get("id_dossier"),
        "items": items,
    }
