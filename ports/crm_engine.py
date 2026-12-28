"""What the procedures engine reads from the CRM, and nothing else.

Raw SQL on the CRM session, like ``crm_core_sqlalchemy.py``:

- the community's regulator and whether this module is active for it. Read
  on EVERY event, never cached: a deactivation must stop the very next event
  (spec, "Activation du module"). ``require_feature`` cannot serve here: it is
  a FastAPI dependency reading request ContextVars, and a consumer has neither.
- which subjects the core already tracks in ``regulatory_link_status`` (the
  authorised state), so an event that changes nothing is recognised, and the
  episodes themselves, which ``engine.effects`` compares its plan with;
- the photo the baseline is built from: each operation, its current meters,
  its approved key.
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.const import FeatureName, RegulatoryStatus

#: (origin procedure, subject type, subject ref, number of the stay there): the
#: identity of a row, UNIQUE in the core.
RowKey = tuple[int, int, str, int]


class Days(NamedTuple):
    """The days of a record of a meter in an operation, both included (``last``
    None: no end). ``since``: the first day of its run, the records there that
    follow one another without a day out."""

    first: datetime.date
    last: datetime.date | None
    since: datetime.date


# The statuses in which a subject counts as part of the operation, the same set
# the core's EXCLUDE constraint guards.
TRACKED_STATUSES = (
    RegulatoryStatus.PENDING_GRD,
    RegulatoryStatus.PENDING_REGULATOR,
    RegulatoryStatus.AUTHORIZED,
    RegulatoryStatus.ACTIVE,
)


@dataclass(frozen=True)
class CommunityModuleState:
    exists: bool
    regulator: str | None = None
    active: bool = False
    # community_subscription.updated_at: when the subscription last changed,
    # the best the CRM can say about when it was switched on or off.
    changed_at: datetime.datetime | None = None


@dataclass(frozen=True)
class PhotoMeter:
    id_sharing_operation: int
    ean: str
    id_member: int | None
    grd: str | None
    injection_status: int | None
    start_date: datetime.date | None
    # The CRM's own status (meter_data.status): 1 active, 3 waiting for the
    # GRD, 4 waiting for the manager. A waiting meter is photographed too, or
    # it would have no episode, so no status, once the module is on.
    status: int = 1
    # The first day of its stay in the operation, over the records that follow
    # each other there: the day the core announced it entered.
    since: datetime.date | None = None


@dataclass(frozen=True)
class PhotoKey:
    id_sharing_operation: int
    id_key: int
    name: str
    start_date: datetime.date


@dataclass(frozen=True)
class CommunityPhoto:
    operations: dict[int, str] = field(default_factory=dict)  # id -> name
    meters: tuple[PhotoMeter, ...] = ()
    keys: tuple[PhotoKey, ...] = ()


@dataclass(frozen=True)
class Episode:
    """A ``regulatory_link_status`` row: what the core holds as authorised."""

    id: int
    id_sharing_operation: int
    subject_type: int
    subject_ref: str
    id_dossier_origin: int
    regulatory_status: int
    valid_from: datetime.date | None
    valid_to: datetime.date | None
    regulatory_ref: str | None = None
    # The stays of one meter in one procedure are numbered from 1; a key is 1.
    episode_no: int = 1

    @property
    def key(self) -> RowKey:
        return (self.id_dossier_origin, self.subject_type, self.subject_ref, self.episode_no)


class EngineCrmRead(Protocol):
    async def module_state(self, id_community: int) -> CommunityModuleState: ...

    async def community_photo(self, id_community: int, *, on: datetime.date) -> CommunityPhoto:
        """The operations, their meters and approved keys on day ``on``."""
        ...

    async def left(
        self, id_community: int, eans: Sequence[str], *, on: datetime.date
    ) -> dict[tuple[int, str], datetime.date]:
        """{(operation, EAN): the day after the last day of its records there}
        for each of these meters' records over before ``on``."""
        ...

    async def episodes(self, id_community: int, *, statuses: Sequence[int]) -> list[Episode]:
        """The community's episodes in one of ``statuses``."""
        ...

    async def communities_with_module(self) -> list[int]:
        """Every community whose subscription to this module is active: what
        the daily jobs run for."""
        ...

    async def tracked_subjects(
        self,
        *,
        id_community: int,
        id_sharing_operation: int,
        subject_type: int,
        refs: Sequence[str],
        on: datetime.date,
    ) -> set[str]:
        """The ``refs`` the core tracks in this operation on day ``on``."""
        ...

    async def episode_rows(
        self, id_community: int, keys: Sequence[RowKey]
    ) -> dict[RowKey, Episode]:
        """Those of these rows that exist."""
        ...

    async def waiting_records(
        self, id_community: int, eans: Sequence[str]
    ) -> dict[tuple[int, str], list[Days]]:
        """The days of these meters' own records still waiting for the GRD or
        the manager, by (operation, ean), in order."""
        ...

    async def live_episode(
        self,
        id_community: int,
        *,
        id_sharing_operation: int,
        subject_type: int,
        subject_ref: str,
        told: bool = False,
    ) -> Episode | None:
        """The newest episode of a subject in an operation still to notify,
        pending, authorised, active or leaving: what a removal moves.
        ``told``: only those the GRD heard of, not the ones to notify."""
        ...

    async def active_keys(self, id_community: int, id_sharing_operation: int) -> list[Episode]:
        """The operation's key episodes that are active: what a new key ends."""
        ...

    async def meters_in_operation(
        self,
        id_community: int,
        id_sharing_operation: int,
        eans: Sequence[str],
        *,
        on: datetime.date,
    ) -> set[str]:
        """The ``eans`` the CRM attributes to the operation on day ``on``, at
        any status but inactive (one waiting for its GRD is there)."""
        ...

    async def entering_on(
        self, id_community: int, id_sharing_operation: int, ean: str, *, since: datetime.date
    ) -> datetime.date | None:
        """The first day on or after ``since`` the CRM attributes ``ean`` to
        the operation (at any status but inactive), or None."""
        ...

    async def leaving_on(
        self, id_community: int, id_sharing_operation: int, ean: str, *, since: datetime.date
    ) -> datetime.date | None:
        """The first day on or after ``since`` the CRM no longer attributes
        ``ean`` to the operation (at any status but inactive), or None: it
        stays."""
        ...

    async def current_key(
        self, id_community: int, id_sharing_operation: int, *, on: datetime.date
    ) -> int | None:
        """The operation's approved key on day ``on``."""
        ...

    async def operations_in_use(self, id_community: int, *, on: datetime.date) -> list[int]:
        """The community's operations holding a meter on day ``on`` (active or
        waiting): what a change of the community itself is notified for."""
        ...

    async def stays(
        self, id_community: int, id_sharing_operation: int, ean: str
    ) -> list[tuple[datetime.date | None, datetime.date | None]]:
        """The meter's stays in the operation, by the CRM's records at any
        status but inactive, in order: (first day, last day), None when open.
        Records that follow each other day after day are one stay."""
        ...

    async def keys_after(self, id_community: int, *, on: datetime.date) -> list[PhotoKey]:
        """The approved keys whose first day comes after ``on``, in order: a
        key approved for a later day, which no photo of ``on`` shows. Not one
        closed before it began (another approved for the same day since)."""
        ...


_MODULE_STATE_SQL = text(
    "SELECT c.regulator, s.is_active, s.updated_at "
    "FROM community c "
    "LEFT JOIN community_subscription s "
    "  ON s.id_community = c.id AND s.feature = :feature "
    "WHERE c.id = :id_community"
)

_TRACKED_SQL = text(
    "SELECT DISTINCT subject_ref FROM regulatory_link_status "
    "WHERE id_community = :id_community AND id_sharing_operation = :id_sharing_operation "
    "  AND subject_type = :subject_type AND subject_ref IN :refs "
    "  AND regulatory_status IN :statuses "
    "  AND (valid_from IS NULL OR valid_from <= :on) "
    "  AND (valid_to IS NULL OR valid_to >= :on)"
).bindparams(bindparam("refs", expanding=True), bindparam("statuses", expanding=True))


_OPERATIONS_SQL = text(
    "SELECT id, name FROM sharing_operation WHERE id_community = :id_community ORDER BY id"
)

# One row per meter: its attribution on day `on`, to an operation of the same
# community, active or waiting (for the GRD or the manager). meter_data is a
# dated history; the latest slice covering `on` wins.
# ``since``: a stay begins with a record of another operation, or none, before
# it, whatever its status (crm-backend's ``crossings``), or after days without.
_PHOTO_METERS_SQL = text(
    "WITH records AS ("
    "  SELECT ean, id_sharing_operation, start_date, "
    "         LAG(id_sharing_operation) OVER since IS DISTINCT FROM id_sharing_operation "
    "         OR LAG(end_date) OVER since < start_date - 1 AS enters "
    "  FROM meter_data WHERE id_community = :id_community "
    "  WINDOW since AS (PARTITION BY ean ORDER BY start_date, id)) "
    "SELECT DISTINCT ON (md.ean) md.id_sharing_operation, md.ean, md.id_member, md.grd, "
    "       md.injection_status, md.start_date, md.status, "
    "       (SELECT MAX(r.start_date) FROM records r "
    "        WHERE r.ean = md.ean AND r.id_sharing_operation = md.id_sharing_operation "
    "          AND r.enters AND r.start_date <= md.start_date) AS since "
    "FROM meter_data md "
    "JOIN sharing_operation so "
    "  ON so.id = md.id_sharing_operation AND so.id_community = md.id_community "
    "WHERE md.id_community = :id_community AND md.status IN :in_operation "
    "  AND (md.start_date IS NULL OR md.start_date <= :on) "
    "  AND (md.end_date IS NULL OR md.end_date >= :on) "
    "ORDER BY md.ean, md.start_date DESC NULLS LAST, md.id DESC"
).bindparams(bindparam("in_operation", expanding=True))

# The day after the last record of a meter in an operation it is in no more.
_LEFT_SQL = text(
    "SELECT md.id_sharing_operation, md.ean, MAX(md.end_date) + 1 AS out "
    "FROM meter_data md "
    "WHERE md.id_community = :id_community AND md.ean IN :eans "
    "  AND md.id_sharing_operation IS NOT NULL AND md.end_date < :on "
    "GROUP BY md.id_sharing_operation, md.ean"
).bindparams(bindparam("eans", expanding=True))

# The approved key of each operation on day `on` (sharing_operation_key.status 1).
_PHOTO_KEYS_SQL = text(
    "SELECT DISTINCT ON (sok.id_sharing_operation) sok.id_sharing_operation, sok.id_key, "
    "       ak.name, sok.start_date "
    "FROM sharing_operation_key sok "
    "JOIN allocation_key ak ON ak.id = sok.id_key "
    "WHERE sok.id_community = :id_community AND sok.status = 1 "
    "  AND sok.start_date <= :on AND (sok.end_date IS NULL OR sok.end_date >= :on) "
    "ORDER BY sok.id_sharing_operation, sok.start_date DESC, sok.id DESC"
)

_ACTIVE_COMMUNITIES_SQL = text(
    "SELECT s.id_community FROM community_subscription s "
    "JOIN community c ON c.id = s.id_community "
    "WHERE s.feature = :feature AND s.is_active ORDER BY s.id_community"
)

_EPISODE_COLUMNS = (
    "id, id_sharing_operation, subject_type, subject_ref, id_dossier_origin, "
    "episode_no, regulatory_status, valid_from, valid_to, regulatory_ref "
)

_EPISODES_SQL = text(
    f"SELECT {_EPISODE_COLUMNS}FROM regulatory_link_status "
    "WHERE id_community = :id_community AND regulatory_status IN :statuses "
    "ORDER BY id"
).bindparams(bindparam("statuses", expanding=True))

# Narrowed by origin and ref in SQL, matched on the full identity in Python.
_EPISODE_ROWS_SQL = text(
    f"SELECT {_EPISODE_COLUMNS}FROM regulatory_link_status "
    "WHERE id_community = :id_community AND id_dossier_origin IN :origins "
    "  AND subject_ref IN :refs"
).bindparams(bindparam("origins", expanding=True), bindparam("refs", expanding=True))

_LIVE_EPISODE_SQL = text(
    f"SELECT {_EPISODE_COLUMNS}FROM regulatory_link_status "
    "WHERE id_community = :id_community AND id_sharing_operation = :id_sharing_operation "
    "  AND subject_type = :subject_type AND subject_ref = :subject_ref "
    "  AND regulatory_status IN :statuses "
    "ORDER BY id DESC LIMIT 1"
).bindparams(bindparam("statuses", expanding=True))

_ACTIVE_KEYS_SQL = text(
    f"SELECT {_EPISODE_COLUMNS}FROM regulatory_link_status "
    "WHERE id_community = :id_community AND id_sharing_operation = :id_sharing_operation "
    "  AND subject_type = 2 AND regulatory_status = :active "
    "ORDER BY id"
)

# meter_data.status of a meter in its operation (MeterDataStatus ACTIVE,
# WAITING_GRD, WAITING_MANAGER), and of one the meter left (INACTIVE).
_IN_OPERATION_METER_DATA = [1, 3, 4]
_INACTIVE_METER_DATA = 2
# Those an ACTIVE row turns active (``align_meter_data_with_regulatory``).
_WAITING_METER_DATA = [3, 4]

# One write turns those of ONE run active: the records that follow one another
# without a day out, whatever their status, as that trigger reads them.
_WAITING_RECORDS_SQL = text(
    "SELECT id_sharing_operation, ean, start_date, end_date, "
    "  FIRST_VALUE(start_date) OVER (PARTITION BY id_sharing_operation, ean, run "
    "    ORDER BY start_date) AS since, status IN :waiting AS waits "
    "FROM (SELECT *, COUNT(*) FILTER (WHERE start_date <> after) OVER ("
    "    PARTITION BY id_sharing_operation, ean ORDER BY start_date) AS run "
    "  FROM (SELECT md.*, LAG(md.end_date) OVER (PARTITION BY md.id_sharing_operation, md.ean "
    "      ORDER BY md.start_date) + 1 AS after "
    "    FROM meter_data md WHERE md.id_community = :id_community AND md.ean IN :eans "
    "      AND md.id_sharing_operation IS NOT NULL) AS record) AS record "
    "ORDER BY start_date"
).bindparams(bindparam("eans", expanding=True), bindparam("waiting", expanding=True))

_OPERATIONS_IN_USE_SQL = text(
    "SELECT DISTINCT md.id_sharing_operation FROM meter_data md "
    "JOIN sharing_operation so "
    "  ON so.id = md.id_sharing_operation AND so.id_community = md.id_community "
    "WHERE md.id_community = :id_community AND md.status IN :in_operation "
    "  AND (md.start_date IS NULL OR md.start_date <= :on) "
    "  AND (md.end_date IS NULL OR md.end_date >= :on) "
    "ORDER BY md.id_sharing_operation"
).bindparams(bindparam("in_operation", expanding=True))

_IN_OPERATION_SQL = text(
    "SELECT DISTINCT md.ean FROM meter_data md "
    "WHERE md.id_community = :id_community AND md.id_sharing_operation = :id_sharing_operation "
    "  AND md.ean IN :eans AND md.status <> :inactive "
    "  AND (md.start_date IS NULL OR md.start_date <= :on) "
    "  AND (md.end_date IS NULL OR md.end_date >= :on)"
).bindparams(bindparam("eans", expanding=True))

_ENTERING_SQL = text(
    "SELECT MIN(GREATEST(COALESCE(md.start_date, CAST(:since AS DATE)), CAST(:since AS DATE))) "
    "FROM meter_data md "
    "WHERE md.id_community = :id_community AND md.id_sharing_operation = :id_sharing_operation "
    "  AND md.ean = :ean AND md.status <> :inactive "
    "  AND (md.end_date IS NULL OR md.end_date >= :since)"
)

_STAYS_SQL = text(
    "SELECT md.start_date, md.end_date FROM meter_data md "
    "WHERE md.id_community = :id_community AND md.id_sharing_operation = :id_sharing_operation "
    "  AND md.ean = :ean AND md.status <> :inactive "
    "  AND (md.end_date IS NULL OR md.end_date >= :since) "
    "ORDER BY md.start_date NULLS FIRST"
)

_KEYS_AFTER_SQL = text(
    "SELECT sok.id_sharing_operation, sok.id_key, ak.name, sok.start_date "
    "FROM sharing_operation_key sok "
    "JOIN allocation_key ak ON ak.id = sok.id_key "
    "WHERE sok.id_community = :id_community AND sok.status = 1 AND sok.start_date > :on "
    "  AND (sok.end_date IS NULL OR sok.end_date >= sok.start_date) "
    "ORDER BY sok.id_sharing_operation, sok.start_date, sok.id"
)

_CURRENT_KEY_SQL = text(
    "SELECT sok.id_key FROM sharing_operation_key sok "
    "WHERE sok.id_community = :id_community AND sok.id_sharing_operation = :id_sharing_operation "
    "  AND sok.status = 1 AND sok.start_date <= :on "
    "  AND (sok.end_date IS NULL OR sok.end_date >= :on) "
    "ORDER BY sok.start_date DESC, sok.id DESC LIMIT 1"
)


class SqlEngineCrmRead:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def module_state(self, id_community: int) -> CommunityModuleState:
        row = (
            (
                await self._session.execute(
                    _MODULE_STATE_SQL,
                    {
                        "id_community": id_community,
                        "feature": str(FeatureName.ADMINISTRATIVE_DOCUMENT),
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return CommunityModuleState(exists=False)
        return CommunityModuleState(
            exists=True,
            regulator=row["regulator"],
            active=bool(row["is_active"]),
            changed_at=row["updated_at"],
        )

    async def tracked_subjects(
        self,
        *,
        id_community: int,
        id_sharing_operation: int,
        subject_type: int,
        refs: Sequence[str],
        on: datetime.date,
    ) -> set[str]:
        if not refs:
            return set()
        result = await self._session.execute(
            _TRACKED_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "subject_type": subject_type,
                "refs": list(refs),
                "statuses": [int(s) for s in TRACKED_STATUSES],
                "on": on,
            },
        )
        return {str(ref) for ref in result.scalars()}

    async def community_photo(self, id_community: int, *, on: datetime.date) -> CommunityPhoto:
        operations = {
            int(row.id): str(row.name)
            for row in await self._session.execute(_OPERATIONS_SQL, {"id_community": id_community})
        }
        meters = tuple(
            PhotoMeter(
                id_sharing_operation=int(row.id_sharing_operation),
                ean=str(row.ean),
                id_member=row.id_member,
                grd=row.grd,
                injection_status=row.injection_status,
                start_date=row.start_date,
                status=int(row.status),
                since=row.since,
            )
            for row in await self._session.execute(
                _PHOTO_METERS_SQL,
                {"id_community": id_community, "on": on, "in_operation": _IN_OPERATION_METER_DATA},
            )
        )
        keys = tuple(
            PhotoKey(
                id_sharing_operation=int(row.id_sharing_operation),
                id_key=int(row.id_key),
                name=str(row.name),
                start_date=row.start_date,
            )
            for row in await self._session.execute(
                _PHOTO_KEYS_SQL, {"id_community": id_community, "on": on}
            )
        )
        return CommunityPhoto(operations=operations, meters=meters, keys=keys)

    async def left(
        self, id_community: int, eans: Sequence[str], *, on: datetime.date
    ) -> dict[tuple[int, str], datetime.date]:
        if not eans:
            return {}
        rows = await self._session.execute(
            _LEFT_SQL, {"id_community": id_community, "eans": sorted(set(eans)), "on": on}
        )
        return {(int(row.id_sharing_operation), str(row.ean)): row.out for row in rows}

    async def episodes(self, id_community: int, *, statuses: Sequence[int]) -> list[Episode]:
        if not statuses:
            return []
        result = await self._session.execute(
            _EPISODES_SQL,
            {"id_community": id_community, "statuses": [int(s) for s in statuses]},
        )
        return [_episode(row) for row in result]

    async def waiting_records(
        self, id_community: int, eans: Sequence[str]
    ) -> dict[tuple[int, str], list[Days]]:
        if not eans:
            return {}
        result = await self._session.execute(
            _WAITING_RECORDS_SQL,
            {
                "id_community": id_community,
                "eans": sorted(set(eans)),
                "waiting": _WAITING_METER_DATA,
            },
        )
        found: dict[tuple[int, str], list[Days]] = {}
        for row in result:
            if row.waits:
                days = Days(row.start_date, row.end_date, row.since)
                found.setdefault((int(row.id_sharing_operation), str(row.ean)), []).append(days)
        return found

    async def episode_rows(
        self, id_community: int, keys: Sequence[RowKey]
    ) -> dict[RowKey, Episode]:
        if not keys:
            return {}
        wanted = set(keys)
        result = await self._session.execute(
            _EPISODE_ROWS_SQL,
            {
                "id_community": id_community,
                "origins": sorted({k[0] for k in wanted}),
                "refs": sorted({k[2] for k in wanted}),
            },
        )
        rows = (_episode(row) for row in result)
        return {e.key: e for e in rows if e.key in wanted}

    async def live_episode(
        self,
        id_community: int,
        *,
        id_sharing_operation: int,
        subject_type: int,
        subject_ref: str,
        told: bool = False,
    ) -> Episode | None:
        row = (
            await self._session.execute(
                _LIVE_EPISODE_SQL,
                {
                    "id_community": id_community,
                    "id_sharing_operation": id_sharing_operation,
                    "subject_type": subject_type,
                    "subject_ref": subject_ref,
                    "statuses": list(range(2 if told else 1, 7)),
                },
            )
        ).first()
        return _episode(row) if row is not None else None

    async def entering_on(
        self, id_community: int, id_sharing_operation: int, ean: str, *, since: datetime.date
    ) -> datetime.date | None:
        day = await self._session.scalar(
            _ENTERING_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "ean": ean,
                "inactive": _INACTIVE_METER_DATA,
                "since": since,
            },
        )
        return day if isinstance(day, datetime.date) else None

    async def leaving_on(
        self, id_community: int, id_sharing_operation: int, ean: str, *, since: datetime.date
    ) -> datetime.date | None:
        stays = await self._session.execute(
            _STAYS_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "ean": ean,
                "inactive": _INACTIVE_METER_DATA,
                "since": since,
            },
        )
        out = since
        for start, end in stays.tuples():
            if start is not None and start > out:
                break
            if end is None:
                return None
            out = max(out, end + datetime.timedelta(days=1))
        return out

    async def stays(
        self, id_community: int, id_sharing_operation: int, ean: str
    ) -> list[tuple[datetime.date | None, datetime.date | None]]:
        records = await self._session.execute(
            _STAYS_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "ean": ean,
                "inactive": _INACTIVE_METER_DATA,
                "since": datetime.date.min,
            },
        )
        found: list[tuple[datetime.date | None, datetime.date | None]] = []
        for start, end in records.tuples():
            if found:
                first, last = found[-1]
                if last is None:
                    continue  # an open stay goes on
                if start is None or start <= last + datetime.timedelta(days=1):
                    found[-1] = (first, None if end is None else max(last, end))
                    continue
            found.append((start, end))
        return found

    async def keys_after(self, id_community: int, *, on: datetime.date) -> list[PhotoKey]:
        rows = await self._session.execute(
            _KEYS_AFTER_SQL, {"id_community": id_community, "on": on}
        )
        return [
            PhotoKey(
                id_sharing_operation=int(row.id_sharing_operation),
                id_key=int(row.id_key),
                name=str(row.name),
                start_date=row.start_date,
            )
            for row in rows
        ]

    async def meters_in_operation(
        self,
        id_community: int,
        id_sharing_operation: int,
        eans: Sequence[str],
        *,
        on: datetime.date,
    ) -> set[str]:
        if not eans:
            return set()
        result = await self._session.execute(
            _IN_OPERATION_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "eans": list(eans),
                "inactive": _INACTIVE_METER_DATA,
                "on": on,
            },
        )
        return {str(ean) for ean in result.scalars()}

    async def current_key(
        self, id_community: int, id_sharing_operation: int, *, on: datetime.date
    ) -> int | None:
        key = await self._session.scalar(
            _CURRENT_KEY_SQL,
            {"id_community": id_community, "id_sharing_operation": id_sharing_operation, "on": on},
        )
        return int(key) if key is not None else None

    async def active_keys(self, id_community: int, id_sharing_operation: int) -> list[Episode]:
        result = await self._session.execute(
            _ACTIVE_KEYS_SQL,
            {
                "id_community": id_community,
                "id_sharing_operation": id_sharing_operation,
                "active": int(RegulatoryStatus.ACTIVE),
            },
        )
        return [_episode(row) for row in result]

    async def operations_in_use(self, id_community: int, *, on: datetime.date) -> list[int]:
        result = await self._session.execute(
            _OPERATIONS_IN_USE_SQL,
            {"id_community": id_community, "on": on, "in_operation": _IN_OPERATION_METER_DATA},
        )
        return [int(row[0]) for row in result]

    async def communities_with_module(self) -> list[int]:
        result = await self._session.execute(
            _ACTIVE_COMMUNITIES_SQL, {"feature": str(FeatureName.ADMINISTRATIVE_DOCUMENT)}
        )
        return [int(row) for row in result.scalars()]


def _episode(row: Any) -> Episode:
    return Episode(
        id=int(row.id),
        id_sharing_operation=int(row.id_sharing_operation),
        subject_type=int(row.subject_type),
        subject_ref=str(row.subject_ref),
        id_dossier_origin=int(row.id_dossier_origin),
        regulatory_status=int(row.regulatory_status),
        valid_from=row.valid_from,
        valid_to=row.valid_to,
        regulatory_ref=row.regulatory_ref,
        episode_no=int(row.episode_no),
    )
