"""RFC 5545 export of active deadline estimates. One all-day VEVENT per case and deadline kind, whose UID stays the
same when the estimate is replaced (SEQUENCE increases), plus a preparation alarm. Events carry the case token,
agency and rule only: never the requester's identity, the case title, or any draft subject or body."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

PREP_DAYS = 3


def _text(value: str) -> str:
    return (value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n"))


def _fold(line: str) -> str:
    """Fold content lines at 75 octets without splitting a UTF-8 character."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n ".join(out)


def _stamp(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%Y%m%dT%H%M%SZ")


def build_ics(hawk, case_id: int | None = None) -> str:
    sql = ("SELECT d.*, c.token, a.name AS agency_name, (SELECT COUNT(*) FROM deadlines p WHERE p.case_id=d.case_id"
           " AND p.kind=d.kind AND p.id < d.id) AS seq FROM deadlines d JOIN cases c ON c.id=d.case_id"
           " JOIN agencies a ON a.id=c.agency_id WHERE d.active=1 AND d.due_on IS NOT NULL AND c.status != 'closed'")
    rows = hawk.all(sql + (" AND d.case_id=?" if case_id else "") + " ORDER BY d.due_on, d.id",
                    (case_id,) if case_id else ())
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Records Hawk//Deadline estimates//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH"]
    for d in rows:
        basis, token = json.loads(d["basis"]), d["token"]
        due = date.fromisoformat(d["due_on"])
        label = "Response" if d["kind"] == "response" else "Appeal"
        desc = (f"Estimated {d['kind']} deadline for {d['token']} ({d['agency_name']}). Rule: {basis.get('rule', '')}. "
                f"Citation: {basis.get('citation', '')}. Source: {d['source'].replace('_', ' ')}. "
                f"{basis.get('disclaimer', '')}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{d['token'].lower()}-{d['kind']}@records-hawk.local",
            f"SEQUENCE:{d['seq']}",
            f"DTSTAMP:{_stamp(d['created_at'])}",
            f"LAST-MODIFIED:{_stamp(d['created_at'])}",
            f"DTSTART;VALUE=DATE:{due:%Y%m%d}",
            f"DTEND;VALUE=DATE:{due + timedelta(days=1):%Y%m%d}",
            "SUMMARY:" + _text(f"{label} due (estimate) {token}"),
            "DESCRIPTION:" + _text(desc),
            "TRANSP:TRANSPARENT",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"TRIGGER:-P{PREP_DAYS}D",
            "DESCRIPTION:" + _text(f"Prepare: {label.lower()} deadline estimate for {token} in {PREP_DAYS} days"),
            "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"
