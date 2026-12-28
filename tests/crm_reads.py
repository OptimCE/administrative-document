"""How crm-backend reads ``regulatory_link_status``: which of a subject's rows in
an operation says where it stands on a day (``RegulatoryRepository.
latestBySubject``, ``RANK_SQL``). The CRM's rule, copied once for every proof
that asks what its users see."""

from __future__ import annotations

import datetime

from shared.const import RegulatoryStatus

_OVER = (int(RegulatoryStatus.ENDED), int(RegulatoryStatus.REFUSED))


def rank(
    status: int, start: datetime.date | None, end: datetime.date | None, day: datetime.date
) -> int:
    """The lowest is read, then the highest id. 0: its days cover ``day``."""
    live = RegulatoryStatus.TO_NOTIFY <= status <= RegulatoryStatus.LEAVING
    covers = start is not None and start <= day and (end is None or day <= end)
    if covers and (live or status == RegulatoryStatus.ENDED):
        return 0
    if live:
        return 1
    return 2 if status in _OVER else 3
