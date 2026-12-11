"""Aggregate the filing, mail and usable-document outcomes of a local pilot."""

from datetime import date, datetime
from statistics import median

from .service import Hawk


def pilot_report(hawk: Hawk, since: date | None, include_demo: bool) -> dict:
    start = since.isoformat() if since else ""
    rows = hawk.all("""
        SELECT c.id, c.created_at,
               (SELECT MIN(e.created_at) FROM events e JOIN filings f ON f.id=json_extract(e.data, '$.filing_id')
                WHERE e.case_id=c.id AND e.kind='request_filed' AND (? OR f.transport!='sandbox')) AS filing_recorded,
               EXISTS (SELECT 1 FROM evidence e WHERE e.case_id=c.id AND
                        (e.kind='records' OR EXISTS (SELECT 1 FROM events t
                         WHERE t.case_id=c.id AND t.evidence_id=e.id AND t.kind='record_tagged'))) AS released,
               (SELECT COUNT(*) FROM messages m WHERE m.case_id=c.id AND m.status='matched') AS auto_linked,
               (SELECT COUNT(*) FROM messages m WHERE m.case_id=c.id AND m.status='linked') AS manually_linked
        FROM cases c JOIN agencies a ON a.id=c.agency_id
        WHERE c.created_at >= ? AND (? OR a.synthetic=0)
    """, (int(include_demo), start, int(include_demo)))
    filing_minutes = [
        (datetime.fromisoformat(row["filing_recorded"]) - datetime.fromisoformat(row["created_at"])).total_seconds() / 60
        for row in rows if row["filing_recorded"]
    ]
    automatic = sum(row["auto_linked"] for row in rows)
    manual = sum(row["manually_linked"] for row in rows)
    return {
        "cases_created": len(rows),
        "cases_with_filing_recorded": len(filing_minutes),
        "median_minutes_to_record_filing": round(median(filing_minutes), 1) if filing_minutes else None,
        "cases_with_released_documents": sum(row["released"] for row in rows),
        "replies_auto_linked": automatic,
        "replies_manually_linked": manual,
        "auto_link_share_of_linked_replies": round(automatic / (automatic + manual), 3) if automatic + manual else None,
        "inbox_needing_linking": hawk.one(
            "SELECT COUNT(*) n FROM messages WHERE status='review' AND created_at>=?", (start,),
        )["n"],
    }
