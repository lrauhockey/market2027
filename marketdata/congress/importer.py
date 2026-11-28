"""One import of new disclosures from a source into a CongressStore.

Reads the index for the current and the previous year (America/New_York date),
then fetches only filings that are not stored yet and were filed in the last
LOOKBACK_DAYS. A stored filing is never fetched or written again. Never raises
for source problems: a failed index, a failed PDF or Blocked is reported in the
summary, and what was already written stays. Blocked makes no more requests.
"""
import logging
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

from marketdata.congress.base import STATUSES, Blocked, CongressDataError

log = logging.getLogger(__name__)

LOOKBACK_DAYS = 60
NEW_YORK = ZoneInfo("America/New_York")
COMPARED = ("first_name", "last_name", "suffix", "state_district", "filing_date")


@dataclass
class ImportSummary:
    new_filings: dict = field(default_factory=lambda: dict.fromkeys(STATUSES, 0))  # by status
    new_transactions: int = 0
    conflicts: int = 0
    errors: list = field(default_factory=list)  # one short message each
    blocked: bool = False
    fetched: int = 0  # filings whose PDF was requested


def import_disclosures(source, store, now, limit=None):
    """An ImportSummary. `now` is an aware datetime.

    `limit` keeps only the newest `limit` filings of the window, stored or not, so it
    caps the PDFs fetched and a repeat run with the same limit fetches nothing new.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    today = now.astimezone(NEW_YORK).date()
    oldest = today - timedelta(days=LOOKBACK_DAYS)
    summary = ImportSummary()
    filings = []
    for year in (today.year, today.year - 1):
        try:
            filings.extend(source.filings(year))
        except Blocked as exc:
            summary.blocked = True
            summary.errors.append(f"index {year}: blocked: {exc}")
            return summary
        except CongressDataError as exc:
            summary.errors.append(f"index {year}: {exc}")
    seen = set()
    in_window = 0
    for filing in sorted(filings, key=lambda f: (f.filing_date, f.doc_id), reverse=True):
        key = (filing.source, filing.doc_id)
        if key in seen:
            continue
        seen.add(key)
        stored = store.filing(*key)
        if stored is not None and any(getattr(stored, name) != getattr(filing, name) for name in COMPARED):
            log.warning("%s %s: the index differs from the stored filing; keeping the stored one",
                        filing.source, filing.doc_id)
            summary.conflicts += 1
        if not oldest <= filing.filing_date <= today:
            continue
        in_window += 1
        if stored is not None or (limit is not None and in_window > limit):
            continue
        summary.fetched += 1
        try:
            result = source.transactions(filing)
        except Blocked as exc:
            summary.blocked = True
            summary.errors.append(f"{filing.doc_id}: blocked: {exc}")
            return summary
        except CongressDataError as exc:
            summary.errors.append(f"{filing.doc_id}: {exc}")
            continue
        if store.add(filing, result, now.isoformat()):
            summary.new_filings[result.status] += 1
            summary.new_transactions += len(result.transactions)
    return summary
