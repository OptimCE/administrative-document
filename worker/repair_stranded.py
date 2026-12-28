"""``python -m worker.repair_stranded [--community ID ...] [--apply]``: the rows
the engine left behind before the draft-removal fix (``engine.repair``).

A dry run by default: it lists, per community, each row of the two kinds
``engine.repair`` describes and what the repair would do with it, and writes
nothing.
``--apply`` does it, community by community, through the engine's own paths:
the local transaction committed first, then the removals filed on an ended
operation written to the core, then the badges of every procedure touched
synced, as everywhere. Idempotent: run again, it finds nothing to do (or only
what it leaves to a person).

It takes the daily jobs' lock (``worker.engine_jobs``), so it never runs
beside them; exit code 1 when another replica holds it. Run it from the
worker container, which has ``engine/``, ``ports/``, ``regulators/`` and both
database URLs.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from core.database.database import AsyncSessionCRMFactory, AsyncSessionLocalFactory, local_engine
from domain.regions import region_for_regulator
from engine import repair
from engine.contracts import PluginRegistry
from engine.effects import sync
from engine.events import BRUSSELS
from engine.filing import RegionOf
from ports.core_effects_sqlalchemy import SqlCoreEffects
from ports.crm_engine import SqlEngineCrmRead
from worker.context import with_tenant
from worker.engine_jobs import _JOBS_ADVISORY_LOCK_KEY

logger = logging.getLogger(__name__)


@dataclass
class CommunityRepair:
    id_community: int
    findings: list[repair.Finding]
    applied: bool
    synced: bool = True
    ends_finished: int = 0


async def run(
    local: AsyncSession,
    crm_session: AsyncSession,
    registry: PluginRegistry,
    *,
    communities: Sequence[int] | None = None,
    apply: bool = False,
    now: datetime.datetime | None = None,
    region_of: RegionOf = region_for_regulator,
) -> list[CommunityRepair]:
    """The repair, community by community (every community holding a row
    when none is given). Without ``apply``, reads only and rolls back."""
    now = now or datetime.datetime.now(datetime.UTC)
    today = now.astimezone(BRUSSELS).date()
    crm_read = SqlEngineCrmRead(crm_session)
    ids = list(communities) if communities else await repair.communities(local)
    done = []
    for id_community in ids:
        with with_tenant(id_community):
            if not apply:
                findings = await repair.diagnose(local, crm_read, id_community, today=today)
                await local.rollback()
                await crm_session.rollback()
                done.append(CommunityRepair(id_community, findings, applied=False))
                continue
            repaired = await repair.repair(
                local,
                crm_read,
                registry,
                id_community,
                today=today,
                region_of=region_of,
                now=now,
            )
            await local.commit()
            result = CommunityRepair(id_community, repaired.findings, applied=True)
            ends = sorted(repaired.ended | set(await repair.unfinished_ends(local, id_community)))
            for end_id in ends:
                if await repair.finish_ended(
                    local,
                    crm_session,
                    crm_read,
                    SqlCoreEffects(crm_session),
                    registry,
                    id_community,
                    end_id,
                    now=now,
                ):
                    result.ends_finished += 1
            if repaired.to_sync:
                result.synced = await sync(
                    local,
                    crm_session,
                    crm_read,
                    SqlCoreEffects(crm_session),
                    registry,
                    id_community,
                    sorted(repaired.to_sync),
                    now=now,
                )
            done.append(result)
    return done


def _print(results: Sequence[CommunityRepair]) -> None:
    if not results:
        print("nothing to repair")
    for result in results:
        mode = "applied" if result.applied else "dry run"
        print(f"community {result.id_community} ({mode}): {len(result.findings)} row(s)")
        for line in repair.report(result.findings):
            print(f"  {line}")
        if result.applied:
            print(
                f"  ends finished: {result.ends_finished}; "
                f"badges {'in line' if result.synced else 'NOT synced: see effect_error_json'}"
            )


async def _main(
    communities: Sequence[int],
    apply: bool,
    registry: PluginRegistry,
    *,
    engine: AsyncEngine | None = None,
) -> bool:
    async with (engine or local_engine).connect() as lock:
        acquired = await lock.scalar(select(func.pg_try_advisory_lock(_JOBS_ADVISORY_LOCK_KEY)))
        await lock.commit()
        if not acquired:
            print("another replica runs the daily jobs: try again later")
            return False
        try:
            async with AsyncSessionLocalFactory() as local, AsyncSessionCRMFactory() as crm:
                _print(await run(local, crm, registry, communities=communities, apply=apply))
            return True
        finally:
            await lock.execute(select(func.pg_advisory_unlock(_JOBS_ADVISORY_LOCK_KEY)))
            await lock.commit()


def main(argv: Sequence[str] | None = None) -> int:
    from core.logging import configure_logging
    from regulators.registry import REGISTRY

    parser = argparse.ArgumentParser(
        prog="python -m worker.repair_stranded",
        description="Repair the rows the engine left before the draft-removal fix.",
    )
    parser.add_argument(
        "--community", type=int, action="append", default=[], help="only this community"
    )
    parser.add_argument("--apply", action="store_true", help="write (a dry run otherwise)")
    args = parser.parse_args(argv)
    configure_logging()
    return 0 if asyncio.run(_main(args.community, args.apply, REGISTRY)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
