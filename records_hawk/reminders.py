"""Scheduled reminders. Each reminder has a unique key, so re-running the worker never duplicates one, and
each deadline produces at most two (due soon, overdue). Reminders only queue work; nothing is sent."""
from __future__ import annotations

from datetime import date, timedelta

from .packs import get_pack
from .service import Hawk, utcnow

DUE_SOON_BUSINESS_DAYS = 3
MAX_NEW_PER_RUN = 200


def run_reminders(hawk: Hawk) -> dict:
    today = hawk.today()
    created = 0
    # Resolve reminders whose deadline was superseded, whose receipt arrived, or whose case closed.
    for r in hawk.all("SELECT r.id, r.key, r.kind, c.status FROM reminders r JOIN cases c ON c.id=r.case_id"
                      " WHERE r.status='open'"):
        stale = r["status"] == "closed"
        if r["kind"] in ("due_soon", "overdue"):
            stale = stale or not hawk.one("SELECT 1 FROM deadlines WHERE id=? AND active=1",
                                          (int(r["key"].split(":")[1]),))
        elif r["kind"] == "no_receipt":
            stale = stale or r["status"] != "filed"
        if stale:
            hawk.db.execute("UPDATE reminders SET status='done', resolved_at=? WHERE id=?", (utcnow(), r["id"]))

    def add(case_id: int, key: str, kind: str, message: str, due: str) -> None:
        nonlocal created
        if created >= MAX_NEW_PER_RUN:
            return
        cur = hawk.db.execute("INSERT OR IGNORE INTO reminders (case_id, key, kind, message, due_on, created_at)"
                              " VALUES (?,?,?,?,?,?)", (case_id, key, kind, message, due, utcnow()))
        created += cur.rowcount

    rows = hawk.all("SELECT d.*, c.jurisdiction, c.token, c.agency_id FROM deadlines d JOIN cases c ON c.id=d.case_id"
                    " WHERE d.active=1 AND d.due_on IS NOT NULL AND c.status != 'closed'")
    for d in rows:
        due = date.fromisoformat(d["due_on"])
        # The agency's office calendar drives its own response clock; appeal bodies keep the jurisdiction calendar.
        cal = hawk.calendar(d["jurisdiction"], d["agency_id"] if d["kind"] == "response" else None)
        label = "Response" if d["kind"] == "response" else "Appeal"
        if due < today:
            action = ("draft a follow-up or record a deemed denial" if d["kind"] == "response"
                      else "the estimated appeal window has passed; check with the appeal body")
            add(d["case_id"], f"dl:{d['id']}:overdue", "overdue", f"{d['token']}: {label} was due {d['due_on']}; {action}.",
                d["due_on"])
        elif due <= cal.add_business_days(today, DUE_SOON_BUSINESS_DAYS)[0]:
            add(d["case_id"], f"dl:{d['id']}:due_soon", "due_soon", f"{d['token']}: {label} estimate due {d['due_on']}.",
                d["due_on"])

    # Filed requests with no recorded receipt after the pack's follow-up interval.
    for c in hawk.all("SELECT * FROM cases WHERE status='filed'"):
        f = hawk.one("SELECT submitted_on FROM filings WHERE case_id=? AND kind='request' AND state IN ('sent','recorded')"
                     " ORDER BY id LIMIT 1", (c["id"],))
        if not f or not f["submitted_on"]:
            continue
        after = get_pack(c["jurisdiction"])["followup_after_days"]
        due = date.fromisoformat(f["submitted_on"]) + timedelta(days=after)
        if today >= due:
            add(c["id"], f"case:{c['id']}:no_receipt", "no_receipt",
                f"{c['token']}: no receipt recorded {after} days after filing; confirm receipt or draft a follow-up.",
                due.isoformat())
    hawk.db.commit()
    return {"created": created, "open": hawk.one("SELECT COUNT(*) n FROM reminders WHERE status='open'")["n"]}


def open_reminders(hawk: Hawk):
    return hawk.all("SELECT r.*, c.title, c.token FROM reminders r JOIN cases c ON c.id=r.case_id"
                    " WHERE r.status='open' ORDER BY r.due_on, r.id")


def dismiss(hawk: Hawk, reminder_id: int) -> None:
    hawk.db.execute("UPDATE reminders SET status='dismissed', resolved_at=? WHERE id=?", (utcnow(), reminder_id))
    hawk.db.commit()


def due_summary(hawk: Hawk, days: int = 14) -> list[dict]:
    horizon = (hawk.today() + timedelta(days=days)).isoformat()
    rows = hawk.all("SELECT d.kind, d.due_on, d.source, c.id AS case_id, c.token, c.title, c.status FROM deadlines d"
                    " JOIN cases c ON c.id=d.case_id WHERE d.active=1 AND d.due_on IS NOT NULL AND d.due_on <= ?"
                    " AND c.status != 'closed' ORDER BY d.due_on", (horizon,))
    return [dict(r) for r in rows]
