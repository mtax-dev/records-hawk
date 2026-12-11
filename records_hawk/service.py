"""Service layer shared by the web UI, CLI and worker. All writes go through here."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from string import Template
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import deadlines as dl
from .calendar import BusinessCalendar
from .config import Config
from .db import connect, init_db
from .evidence import EvidenceStore, safe_filename, sha256
from .packs import all_packs, get_pack

EMAIL_RE = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[A-Za-z0-9-]{2,}$")
TOKEN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

STATUSES = {
    "draft": "Draft",
    "filed": "Filed, awaiting receipt",
    "awaiting_response": "Awaiting response",
    "extended": "Extended by agency",
    "clarification": "Clarification requested",
    "fee_pending": "Fee estimate pending",
    "granted": "Granted",
    "partial": "Partially granted",
    "denied": "Denied",
    "no_response": "No response (deemed denial)",
    "records_received": "Records received",
    "appeal_filed": "Appeal filed",
    "appeal_decided": "Appeal decided",
    "closed": "Closed",
}

SUBMISSION_METHODS = {"email": "Email", "portal": "Web portal", "mail": "Postal mail", "in_person": "In person"}
APPEAL_METHODS = {"manual": "Manual / see notes", "email": "Email", "portal": "Web portal", "mail": "Postal mail"}
EVIDENCE_KINDS = {
    "official_form": "Completed official form",
    "confirmation": "Submission confirmation",
    "agency_letter": "Agency letter or notice",
    "records": "Released records",
    "outbound_email": "Outbound email (raw)",
    "inbound_email": "Inbound email (raw)",
    "attachment": "Email attachment",
    "draft_copy": "Saved draft copy",
    "other": "Other",
}
RECEIPT_BASES = {
    "agency_ack": "Agency acknowledgment states receipt date",
    "portal": "Portal confirmation",
    "delivery": "Delivery proof (certified mail, courier, fax report)",
    "in_person": "Hand delivery receipt",
    "email_timestamp": "Email timestamp (agency mailbox received time)",
    "operator": "Operator judgment (documented in summary)",
}
# Only explicit portal/email timestamps may move receipt past an operator-confirmed office cutoff.
TIMESTAMP_BASES = ("portal", "email_timestamp")


def local_receipt(tz_name: str, day: date, raw: str) -> datetime:
    """Parse 'HH:MM' (office local time on `day`) or an ISO timestamp with offset into the office's zone."""
    tz = ZoneInfo(tz_name)
    if re.fullmatch(r"\d{1,2}:\d{2}", raw):
        hh, mm = (int(x) for x in raw.split(":"))
        if hh > 23 or mm > 59:
            raise ValueError("Use 24-hour HH:MM.")
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Use HH:MM (office local time) or an ISO timestamp such as 2026-12-01T17:45-05:00.") from None
    if dt.tzinfo is None:
        raise ValueError("Include the UTC offset shown on the portal or email, e.g. -05:00.")
    dt = dt.astimezone(tz)
    if dt.date() != day:
        raise ValueError(f"That timestamp falls on {dt.date()} in {tz_name}; record that date as received.")
    return dt
CLOSE_REASONS = {
    "fulfilled": "Records received / request fulfilled",
    "withdrawn": "Withdrawn by requester",
    "denied_final": "Denied; no further appeal",
    "appeal_resolved": "Appeal resolved",
    "abandoned": "Abandoned / no longer needed",
    "other": "Other (explain)",
}

# Event kinds the operator can record. `status` is the case status after the event.
EVENT_KINDS: dict[str, dict] = {
    "receipt": {"label": "Agency receipt (starts the response clock)", "fields": ["receipt_basis"],
                "status": "awaiting_response",
                "help": "Record the date the designated office received the request. The response clock "
                        "starts only here."},
    "acknowledgement": {"label": "Acknowledgment / tracking number", "fields": ["tracking_number"], "status": None,
                        "help": "An acknowledgment does not start the clock by itself. If it states a receipt "
                                "date, also record Agency receipt."},
    "extension": {"label": "Extension or changed due date", "fields": ["new_due_date"], "status": "extended",
                  "evidence_required": True,
                  "help": "Enter the date the agency's notice states. Evidence (the notice) is required."},
    "manual_due_date": {"label": "Set a due date manually (exception)", "fields": ["deadline_kind", "new_due_date"],
                        "status": None, "summary_required": True,
                        "help": "Use only when the computed estimate does not apply. The reason is kept with "
                                "the date and the previous calculation is preserved."},
    "fee_estimate": {"label": "Fee estimate received", "fields": ["amount"], "status": "fee_pending",
                     "help": "Records Hawk compares the estimate with your fee cap; it never approves payment."},
    "fee_response": {"label": "Your fee decision", "fields": ["decision"], "status": "awaiting_response",
                     "help": "Record what you told the agency. Payments happen outside Records Hawk."},
    "clarification_requested": {"label": "Agency asked for clarification", "fields": [], "status": "clarification",
                                "help": "Clock effects are not assumed. If the agency states a new date, record "
                                        "an extension with that notice."},
    "clarification_answered": {"label": "You answered the clarification", "fields": [],
                               "status": "awaiting_response", "help": ""},
    "determination": {"label": "Determination (granted / partial / denied)", "fields": ["outcome", "stated_appeal_date"],
                      "status": "@outcome",
                      "help": "Use the date on the notice for federal FOIA, the mailing date for PA, or the date "
                              "you received the written denial for a New Jersey GRC complaint. Enter federal "
                              "appeal deadlines from the notice."},
    "no_response": {"label": "No response by due date (deemed denial)", "fields": [], "status": "no_response",
                    "help": "Record when you checked for a response. You can do this after the response due date "
                            "has passed. Where applicable, the appeal estimate uses the missed due date."},
    "records_received": {"label": "Records received", "fields": [], "status": "records_received",
                         "help": "Upload the released records as evidence."},
    "appeal_decision": {"label": "Appeal decision", "fields": [], "status": "appeal_decided",
                        "summary_required": True, "help": "Summarize the decision and upload it."},
    "note": {"label": "Note", "fields": [], "status": None, "summary_required": True, "help": ""},
}
SYSTEM_EVENT_LABELS = {
    "created": "Case created", "request_filed": "Request filed", "followup_sent": "Follow-up sent",
    "appeal_filed": "Appeal filed", "reply_sent": "Reply sent", "correspondence_received": "Correspondence received",
    "correspondence_linked": "Correspondence linked manually", "evidence_added": "Evidence added",
    "send_failed": "Send failed (not delivered)", "send_ambiguous": "Send outcome ambiguous",
    "ambiguous_resolved": "Ambiguous send resolved", "draft_copy_saved": "Draft copy saved", "closed": "Case closed",
}
DRAFT_KINDS = {"request": "Request", "followup": "Follow-up", "appeal": "Appeal", "reply": "Reply"}
FILED_EVENT = {"request": "request_filed", "followup": "followup_sent", "appeal": "appeal_filed", "reply": "reply_sent"}


def event_label(kind: str) -> str:
    return EVENT_KINDS.get(kind, {}).get("label") or SYSTEM_EVENT_LABELS.get(kind, kind.replace("_", " ").title())


def parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match(value or ""))


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


class Hawk:
    def __init__(self, cfg: Config, transport=None, imap_factory: Callable | None = None,
                 today: Callable[[], date] | None = None):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.evidence = EvidenceStore(cfg.evidence_dir)
        self._local = threading.local()
        self._transport = transport
        self.imap_factory = imap_factory
        self.today = today or date.today
        init_db(self.db)

    # ---- infrastructure -------------------------------------------------
    @property
    def db(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = connect(self.cfg.db_path)
        return conn

    @property
    def transport(self):
        if self._transport is None:
            from .mail import default_transport
            self._transport = default_transport(self.cfg)
        return self._transport

    def secret_key(self) -> bytes:
        path = self.cfg.data_dir / "secret_key"
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(secrets.token_bytes(32))
        return path.read_bytes()

    def calendar(self, jurisdiction: str, agency_id: int | None = None) -> BusinessCalendar:
        """Jurisdiction calendar; with agency_id, that office's source-backed overrides take precedence.
        Pass agency_id only for the agency's own response clock, never for an independent appeal body."""
        rows = self.db.execute("SELECT day, note FROM closures WHERE jurisdiction IN ('*', ?)", (jurisdiction,))
        office = {date.fromisoformat(r["day"]): (bool(r["is_open"]), r["note"], r["source_url"])
                  for r in self.agency_days(agency_id)} if agency_id else None
        return BusinessCalendar({date.fromisoformat(r["day"]): r["note"] for r in rows}, office=office)

    def agency_days(self, agency_id: int):
        return self.all("SELECT * FROM agency_days WHERE agency_id=? ORDER BY day", (agency_id,))

    def add_agency_day(self, agency_id: int, form: dict) -> None:
        g = lambda k: (form.get(k) or "").strip()  # noqa: E731
        errors = {}
        if not self.agency(agency_id):
            errors["agency"] = "Unknown agency."
        if not parse_date(g("day")):
            errors["day"] = "Use YYYY-MM-DD."
        if g("is_open") not in ("0", "1"):
            errors["is_open"] = "Choose open or closed."
        if not g("note"):
            errors["note"] = "Describe the override (e.g. 'Office closed: county holiday')."
        if not g("source_url").startswith("https://"):
            errors["source_url"] = "Link the official https page that states this office schedule."
        if errors:
            raise ValidationError(errors)
        self.db.execute("INSERT OR REPLACE INTO agency_days (agency_id, day, is_open, note, source_url, created_at)"
                        " VALUES (?,?,?,?,?,?)", (agency_id, g("day"), int(g("is_open")), g("note")[:300],
                                                  g("source_url"), utcnow()))
        self.db.commit()

    def office_info(self, agency) -> dict | None:
        """Office-calendar provenance recorded in a response basis; None keeps the previous basis shape."""
        if not (agency["office_source_url"] or self.agency_days(agency["id"])):
            return None
        return {k: agency[k] for k in ("time_zone", "receipt_cutoff", "cutoff_confirmed", "office_source_url",
                                       "office_verified_on")} | {"agency": agency["name"]}

    def one(self, sql: str, args=()):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, args=()):
        return self.db.execute(sql, args).fetchall()

    def is_empty(self) -> bool:
        return not self.one("SELECT 1 FROM cases LIMIT 1") and not self.one("SELECT 1 FROM agencies LIMIT 1")

    # ---- evidence -------------------------------------------------------
    def add_evidence(self, case_id: int | None, data: bytes, filename: str, content_type: str, kind: str,
                     source: str, parent_id: int | None = None, description: str = "", commit: bool = True) -> int:
        digest = self.evidence.put(data)
        cur = self.db.execute(
            "INSERT INTO evidence (case_id, sha256, size, filename, content_type, kind, source, parent_id,"
            " description, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (case_id, digest, len(data), safe_filename(filename), content_type or "application/octet-stream",
             kind if kind in EVIDENCE_KINDS else "other", source, parent_id, description[:500], utcnow()))
        if commit:
            self.db.commit()
        return cur.lastrowid

    def upload_evidence(self, case_id: int, filename: str, data: bytes, content_type: str, kind: str,
                        description: str = "", actor: str = "ui") -> int:
        if not data:
            raise ValidationError({"file": "Choose a non-empty file."})
        if len(data) > self.cfg.max_attachment_bytes:
            raise ValidationError({"file": f"File exceeds the {self.cfg.max_attachment_bytes // 1048576} MB limit."})
        if kind not in EVIDENCE_KINDS:
            raise ValidationError({"kind": "Choose an evidence type."})
        eid = self.add_evidence(case_id, data, filename, content_type, kind, "upload", description=description,
                                commit=False)
        self._event(case_id, "evidence_added", self.today(), f"{EVIDENCE_KINDS[kind]}: {safe_filename(filename)}",
                    evidence_id=eid, actor=actor)
        self.db.commit()
        return eid

    def case_evidence(self, case_id: int):
        return self.all("SELECT * FROM evidence WHERE case_id=? ORDER BY id", (case_id,))

    # ---- agencies -------------------------------------------------------
    def save_agency(self, form: dict, agency_id: int | None = None) -> int:
        f = {k: (form.get(k) or "").strip() for k in (
            "jurisdiction", "name", "role", "submission_method", "submission_email", "portal_url",
            "mailing_address", "form_url", "appeal_method", "appeal_email", "appeal_url", "appeal_notes",
            "source_url", "verified_on", "notes", "time_zone", "receipt_cutoff", "office_source_url",
            "office_verified_on")}
        form_required = 1 if form.get("form_required") else 0
        cutoff_confirmed = 1 if form.get("cutoff_confirmed") else 0
        errors: dict[str, str] = {}
        if f["time_zone"]:
            try:
                ZoneInfo(f["time_zone"])
            except (ZoneInfoNotFoundError, ValueError):
                errors["time_zone"] = "Use an IANA time zone such as America/New_York."
        if f["receipt_cutoff"]:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", f["receipt_cutoff"]):
                errors["receipt_cutoff"] = "Use 24-hour HH:MM, e.g. 16:30."
            elif not f["time_zone"]:
                errors["time_zone"] = "A receipt cutoff needs the office's time zone."
        if cutoff_confirmed and not f["receipt_cutoff"]:
            errors["receipt_cutoff"] = "Enter the cutoff time you confirmed."
        if f["time_zone"] or f["receipt_cutoff"] or f["office_source_url"]:
            if not f["office_source_url"].startswith("https://"):
                errors["office_source_url"] = "Link the official https page stating the office hours or receipt rule."
            office_checked = parse_date(f["office_verified_on"])
            if not office_checked or office_checked > self.today():
                errors["office_verified_on"] = "Enter the date you checked the office rule (not in the future)."
        if f["jurisdiction"] not in all_packs():
            errors["jurisdiction"] = "Choose a jurisdiction."
        if not f["name"]:
            errors["name"] = "Agency name is required."
        method = f["submission_method"]
        if method not in SUBMISSION_METHODS:
            errors["submission_method"] = "Choose how this agency accepts requests."
        if method == "email" and not valid_email(f["submission_email"]):
            errors["submission_email"] = "Enter the request email address shown on the official source."
        if f["submission_email"] and not valid_email(f["submission_email"]):
            errors["submission_email"] = "Not a valid email address."
        if method == "portal" and not f["portal_url"].startswith("https://"):
            errors["portal_url"] = "Enter the official portal URL (https://)."
        if method in ("mail", "in_person") and not f["mailing_address"]:
            errors["mailing_address"] = "Enter the address shown on the official source."
        for key in ("form_url", "appeal_url", "portal_url"):
            if f[key] and not f[key].startswith(("https://", "http://")):
                errors[key] = "Must be an http(s) URL."
        if form_required and not f["form_url"]:
            errors["form_url"] = "Link the official form when the agency requires it."
        if f["appeal_method"] not in APPEAL_METHODS:
            f["appeal_method"] = "manual"
        if f["appeal_method"] == "email" and not valid_email(f["appeal_email"]):
            errors["appeal_email"] = "Enter the appeal email address shown on the official source."
        if not f["source_url"].startswith(("https://", "http://")):
            errors["source_url"] = "Enter the official page where you verified this route."
        verified = parse_date(f["verified_on"])
        if not verified or verified > self.today():
            errors["verified_on"] = "Enter the date you checked the official source (not in the future)."
        if not form.get("attest"):
            errors["attest"] = "Confirm you copied this route from the official source."
        if errors:
            raise ValidationError(errors)
        now = utcnow()
        cols = list(f.keys()) + ["form_required", "cutoff_confirmed"]
        vals = list(f.values()) + [form_required, cutoff_confirmed]
        if agency_id:
            sets = ", ".join(f"{c}=?" for c in cols)
            self.db.execute(f"UPDATE agencies SET {sets}, updated_at=? WHERE id=?", (*vals, now, agency_id))
        else:
            synthetic = 1 if form.get("synthetic") else 0
            cur = self.db.execute(
                f"INSERT INTO agencies ({', '.join(cols)}, synthetic, created_at, updated_at)"
                f" VALUES ({', '.join('?' * len(cols))}, ?, ?, ?)", (*vals, synthetic, now, now))
            agency_id = cur.lastrowid
        self.db.commit()
        return agency_id

    def agency(self, agency_id: int):
        return self.one("SELECT * FROM agencies WHERE id=?", (agency_id,))

    def agencies(self, jurisdiction: str | None = None):
        if jurisdiction:
            return self.all("SELECT * FROM agencies WHERE jurisdiction=? ORDER BY name", (jurisdiction,))
        return self.all("SELECT * FROM agencies ORDER BY jurisdiction, name")

    def agency_stale(self, agency) -> bool:
        verified = parse_date(agency["verified_on"])
        return not verified or (self.today() - verified).days > 365

    # ---- cases ----------------------------------------------------------
    def create_case(self, form: dict, actor: str = "ui") -> int:
        f = {k: (form.get(k) or "").strip() for k in (
            "jurisdiction", "agency_id", "title", "requester_name", "requester_email", "requester_address",
            "requester_phone", "description", "date_from", "date_to", "record_format", "fee_cap",
            "fee_waiver_reason")}
        errors: dict[str, str] = {}
        agency = self.agency(int(f["agency_id"])) if f["agency_id"].isdigit() else None
        if f["jurisdiction"] not in all_packs():
            errors["jurisdiction"] = "Choose a jurisdiction."
        if not agency:
            errors["agency_id"] = "Choose an agency route (add one first if the list is empty)."
        elif agency["jurisdiction"] != f["jurisdiction"]:
            errors["agency_id"] = "This agency belongs to a different jurisdiction."
        if not f["title"] or len(f["title"]) > 160:
            errors["title"] = "Give the case a short title (up to 160 characters)."
        if not f["requester_name"]:
            errors["requester_name"] = "Requester name is required."
        if f["requester_email"] and not valid_email(f["requester_email"]):
            errors["requester_email"] = "Not a valid email address."
        if not f["requester_email"] and not f["requester_address"]:
            errors["requester_address"] = "Give an email or postal address for the agency to reply to."
        if len(f["description"]) < 20:
            errors["description"] = "Describe the records specifically (at least 20 characters)."
        d_from, d_to = parse_date(f["date_from"]), parse_date(f["date_to"])
        if f["date_from"] and not d_from:
            errors["date_from"] = "Use YYYY-MM-DD."
        if f["date_to"] and not d_to:
            errors["date_to"] = "Use YYYY-MM-DD."
        if d_from and d_to and d_from > d_to:
            errors["date_to"] = "End date is before start date."
        if f["fee_cap"]:
            try:
                if Decimal(f["fee_cap"]) < 0:
                    raise InvalidOperation
                f["fee_cap"] = str(Decimal(f["fee_cap"]).quantize(Decimal("0.01")))
            except InvalidOperation:
                errors["fee_cap"] = "Enter a dollar amount such as 25 or 25.00."
        if errors:
            raise ValidationError(errors)
        pack = get_pack(f["jurisdiction"])
        f["record_format"] = f["record_format"] or "Electronic copies (PDF or native format) by email"
        token = self._new_token()
        now = utcnow()
        cols = [k for k in f if k != "agency_id"]
        cur = self.db.execute(
            f"INSERT INTO cases (token, pack_version, agency_id, {', '.join(cols)}, created_at, updated_at)"
            f" VALUES (?, ?, ?, {', '.join('?' * len(cols))}, ?, ?)",
            (token, pack["version"], agency["id"], *[f[c] for c in cols], now, now))
        case_id = cur.lastrowid
        self._event(case_id, "created", self.today(), f"Case created for {agency['name']}", actor=actor)
        self.db.commit()
        self.create_draft(case_id, "request")
        return case_id

    def _new_token(self) -> str:
        while True:
            token = "RH-" + "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(6))
            if not self.one("SELECT 1 FROM cases WHERE token=?", (token,)):
                return token

    def case(self, case_id: int):
        return self.one("SELECT c.*, a.name AS agency_name FROM cases c JOIN agencies a ON a.id=c.agency_id"
                        " WHERE c.id=?", (case_id,))

    def cases(self, include_closed: bool = True):
        sql = ("SELECT c.*, a.name AS agency_name FROM cases c JOIN agencies a ON a.id=c.agency_id"
               + ("" if include_closed else " WHERE c.status != 'closed'") + " ORDER BY c.updated_at DESC")
        return self.all(sql)

    def events(self, case_id: int):
        return self.all("SELECT * FROM events WHERE case_id=? ORDER BY event_date, id", (case_id,))

    def _event(self, case_id: int, kind: str, when: date, summary: str = "", data: dict | None = None,
               evidence_id: int | None = None, actor: str = "ui") -> int:
        cur = self.db.execute(
            "INSERT INTO events (case_id, kind, event_date, summary, data, evidence_id, actor, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (case_id, kind, when.isoformat(), summary[:2000], json.dumps(data or {}, sort_keys=True),
             evidence_id, actor, utcnow()))
        self.db.execute("UPDATE cases SET updated_at=? WHERE id=?", (utcnow(), case_id))
        return cur.lastrowid

    def _set_status(self, case_id: int, status: str) -> None:
        self.db.execute("UPDATE cases SET status=?, updated_at=? WHERE id=?", (status, utcnow(), case_id))

    # ---- deadlines ------------------------------------------------------
    def deadlines(self, case_id: int, active_only: bool = True):
        sql = "SELECT * FROM deadlines WHERE case_id=?" + (" AND active=1" if active_only else "") + " ORDER BY id"
        out = []
        for row in self.all(sql, (case_id,)):
            d = dict(row)
            d["basis"] = json.loads(row["basis"])
            out.append(d)
        return out

    def active_deadline(self, case_id: int, kind: str):
        return next((d for d in self.deadlines(case_id) if d["kind"] == kind), None)

    def _set_deadline(self, case_id: int, kind: str, due: date | None, source: str, basis: dict,
                      event_id: int | None, reason: str) -> None:
        self.db.execute("UPDATE deadlines SET active=0, superseded_reason=? WHERE case_id=? AND kind=? AND active=1",
                        (reason, case_id, kind))
        self.db.execute(
            "INSERT INTO deadlines (case_id, kind, due_on, source, basis, active, event_id, created_at)"
            " VALUES (?,?,?,?,?,1,?,?)",
            (case_id, kind, due.isoformat() if due else None, source, json.dumps(basis, sort_keys=True),
             event_id, utcnow()))

    def _retire_deadline(self, case_id: int, kind: str, reason: str) -> None:
        self.db.execute("UPDATE deadlines SET active=0, superseded_reason=? WHERE case_id=? AND kind=? AND active=1",
                        (reason, case_id, kind))

    # ---- events ---------------------------------------------------------
    def record_event(self, case_id: int, kind: str, form: dict, upload: tuple | None = None,
                     message_row_id: int | None = None, actor: str = "ui") -> tuple[int, list[str]]:
        """Validate and record an operator event. Returns (event_id, warnings)."""
        case = self.case(case_id)
        if not case:
            raise ValidationError({"case": "Unknown case."})
        spec = EVENT_KINDS.get(kind)
        if not spec:
            raise ValidationError({"kind": "Unknown event type."})
        if case["status"] == "closed" and kind != "note":
            raise ValidationError({"kind": "Case is closed; only notes can be added."})
        pack = get_pack(case["jurisdiction"])
        cal = self.calendar(case["jurisdiction"])
        g = lambda k: (form.get(k) or "").strip()  # noqa: E731
        errors: dict[str, str] = {}
        warnings: list[str] = []
        when = parse_date(g("event_date"))
        if not when:
            errors["event_date"] = "Enter the date (YYYY-MM-DD)."
        elif when > self.today():
            errors["event_date"] = "Date cannot be in the future."
        summary = g("summary")
        if spec.get("summary_required") and not summary:
            errors["summary"] = "Explain this entry."
        data: dict = {}

        # Evidence: an existing item, a linked message, or a new upload.
        evidence_id = None
        if g("evidence_id").isdigit():
            ev = self.one("SELECT id FROM evidence WHERE id=? AND case_id=?", (int(g("evidence_id")), case_id))
            if not ev:
                errors["evidence_id"] = "Choose evidence from this case."
            else:
                evidence_id = ev["id"]
        msg = None
        if message_row_id:
            msg = self.one("SELECT * FROM messages WHERE id=?", (message_row_id,))
            if not msg or msg["case_id"] != case_id:
                errors["message"] = "That message is not linked to this case."
            elif evidence_id is None:
                evidence_id = msg["evidence_id"]
        if upload and upload[1]:
            if len(upload[1]) > self.cfg.max_attachment_bytes:
                errors["file"] = "File is too large."
        elif spec.get("evidence_required") and evidence_id is None:
            errors["evidence_id"] = "Attach the agency notice (choose existing evidence or upload it)."

        if kind == "receipt":
            if g("receipt_basis") not in RECEIPT_BASES:
                errors["receipt_basis"] = "Say how you know the receipt date."
            if not self.one("SELECT 1 FROM filings WHERE case_id=? AND kind='request' AND state IN ('sent','recorded')",
                            (case_id,)):
                errors["kind"] = "Record the request filing first (send it or record a manual handoff)."
            data["receipt_basis"] = g("receipt_basis")
            agency = self.agency(case["agency_id"])
            office_cal = self.calendar(case["jurisdiction"], agency["id"])
            local_dt = None
            if g("receipt_time"):
                data["receipt_time"] = g("receipt_time")[:40]
                usable = agency["time_zone"] and agency["receipt_cutoff"] and agency["cutoff_confirmed"]
                if g("receipt_basis") not in TIMESTAMP_BASES:
                    errors["receipt_time"] = "A receipt time is used only with a portal or email timestamp."
                elif not usable:
                    warnings.append("Receipt time stored for the record only: this agency has no confirmed office "
                                    "cutoff and time zone, so the date-only rule applies.")
                elif when:
                    try:
                        local_dt = local_receipt(agency["time_zone"], when, g("receipt_time"))
                    except ValueError as exc:
                        errors["receipt_time"] = str(exc)
            effective, adjustment = (dl.effective_receipt(office_cal, when, local_dt, dict(agency))
                                     if when else (None, None))
            if adjustment:
                data.update(observed_at=adjustment["observed_at"], effective_receipt_date=effective.isoformat())
        elif kind == "acknowledgement":
            data["tracking_number"] = g("tracking_number")[:100]
        elif kind in ("extension", "manual_due_date"):
            new_due = parse_date(g("new_due_date"))
            if not new_due:
                errors["new_due_date"] = "Enter the new due date (YYYY-MM-DD)."
            dkind = g("deadline_kind") if kind == "manual_due_date" else "response"
            if dkind not in ("response", "appeal"):
                errors["deadline_kind"] = "Choose which deadline to set."
            data.update(new_due_date=g("new_due_date"), deadline_kind=dkind)
            current = self.active_deadline(case_id, "response")
            if kind == "extension" and new_due and current and current["due_on"]:
                limit = pack["extension"].get("max_calendar_days")
                old = date.fromisoformat(current["due_on"])
                if limit and new_due > old + timedelta(days=limit):
                    warnings.append(f"The new date is more than {limit} calendar days after the previous due date "
                                    f"({old}); check the notice against {pack['extension']['citation']}.")
                if when and when > old:
                    warnings.append("The extension notice is dated after the previous due date.")
        elif kind == "fee_estimate":
            try:
                amount = Decimal(g("amount"))
                if amount < 0:
                    raise InvalidOperation
                data["amount"] = str(amount.quantize(Decimal("0.01")))
                if case["fee_cap"] and amount > Decimal(case["fee_cap"]):
                    warnings.append(f"Estimate ${data['amount']} exceeds your fee cap ${case['fee_cap']}. "
                                    "Do not agree to pay without reviewing; consider narrowing or a waiver.")
            except InvalidOperation:
                errors["amount"] = "Enter the amount, e.g. 42.50."
        elif kind == "fee_response":
            if g("decision") not in ("accept", "narrow", "waiver", "decline"):
                errors["decision"] = "Choose your decision."
            data["decision"] = g("decision")
        elif kind == "determination":
            if g("outcome") not in ("granted", "partial", "denied"):
                errors["outcome"] = "Choose the outcome."
            stated = parse_date(g("stated_appeal_date"))
            if g("stated_appeal_date") and not stated:
                errors["stated_appeal_date"] = "Use YYYY-MM-DD."
            data.update(outcome=g("outcome"), stated_appeal_date=g("stated_appeal_date"))
        elif kind == "no_response":
            current = self.active_deadline(case_id, "response")
            if not current or not current["due_on"]:
                errors["kind"] = "There is no active response deadline; record receipt first."
            elif when and when <= date.fromisoformat(current["due_on"]):
                errors["event_date"] = f"Enter a check date after the response deadline ({current['due_on']})."
            else:
                data["missed_due_date"] = current["due_on"]
        if errors:
            raise ValidationError(errors)

        if upload and upload[1]:
            fname, blob, ctype, ekind = upload
            evidence_id = self.add_evidence(case_id, blob, fname, ctype, ekind or "agency_letter", "upload",
                                            commit=False)
        if msg:
            data["message_id"] = msg["id"]
            self.db.execute("UPDATE messages SET classified=1 WHERE id=?", (msg["id"],))
        event_id = self._event(case_id, kind, when, summary, data, evidence_id, actor)
        trigger = f"{event_label(kind)} on {when} (timeline entry #{event_id})"

        if kind == "receipt":
            due, basis = dl.response_deadline(pack, office_cal, effective,
                                              trigger + f"; basis: {RECEIPT_BASES[data['receipt_basis']]}",
                                              adjustment=adjustment, office=self.office_info(agency))
            if adjustment and adjustment["applied"]:
                warnings.append(f"Receipt observed {adjustment['observed_at']} counts as received "
                                f"{effective} under the confirmed office rule; check the agency's live instructions.")
            self._set_deadline(case_id, "response", due, "computed", basis, event_id, "Receipt date re-recorded")
        elif kind in ("extension", "manual_due_date"):
            dkind = data["deadline_kind"]
            source = "agency_notice" if kind == "extension" else "manual"
            basis = dl.manual_basis(pack, dkind, summary or "Agency notice", trigger, source)
            basis["warnings"] = warnings
            self._set_deadline(case_id, dkind, parse_date(data["new_due_date"]), source, basis, event_id,
                               f"Replaced by {event_label(kind).lower()} (#{event_id})")
        elif kind == "determination":
            previous_response = self.active_deadline(case_id, "response")
            self._retire_deadline(case_id, "response", f"Determination received (#{event_id})")
            if data["outcome"] in ("partial", "denied"):
                previous_appeal = self.active_deadline(case_id, "appeal")
                nj_prior_denial = case["jurisdiction"] == "us-nj" and self.one(
                    "SELECT 1 FROM events WHERE case_id=? AND kind='no_response'", (case_id,))
                if nj_prior_denial and previous_appeal:
                    warnings.append("The existing GRC complaint estimate stays in effect. A later response "
                                    "does not restart the GRC clock after a deemed denial.")
                else:
                    anchor = when
                    if case["jurisdiction"] == "us-nj" and previous_response and previous_response["due_on"]:
                        response_due = date.fromisoformat(previous_response["due_on"])
                        if response_due < when:
                            anchor = response_due
                            trigger += f"; earlier response estimate {response_due} may control"
                            warnings.append("The estimate uses the earlier response deadline. Confirm whether "
                                            "the custodian responded in time before relying on a later date.")
                    due, basis = dl.appeal_deadline(pack, cal, anchor, trigger, parse_date(data["stated_appeal_date"]))
                    warnings += basis["warnings"]
                    basis["warnings"] = warnings
                    self._set_deadline(case_id, "appeal", due, "computed" if pack["appeal"]["mode"] != "stated"
                                       else "agency_notice", basis, event_id, "New determination recorded")
        elif kind == "no_response":
            self._retire_deadline(case_id, "response", f"Deemed denial recorded (#{event_id})")
            if pack["no_response"]["appeal_from_deemed_denial"]:
                missed = date.fromisoformat(data["missed_due_date"])
                due, basis = dl.appeal_deadline(pack, cal, missed, f"Missed response deadline {missed}. {trigger}")
                self._set_deadline(case_id, "appeal", due, "computed", basis, event_id, "Deemed denial recorded")
            else:
                warnings.append(pack["no_response"]["note"])
        elif kind == "appeal_decision":
            self._retire_deadline(case_id, "appeal", f"Appeal decided (#{event_id})")

        status = spec["status"]
        if status == "@outcome":
            status = data["outcome"]
        if status:
            self._set_status(case_id, status)
        self.db.commit()
        return event_id, warnings

    # ---- drafts ---------------------------------------------------------
    def template_vars(self, case) -> dict:
        agency = self.agency(case["agency_id"])
        d_from, d_to = case["date_from"], case["date_to"]
        if d_from and d_to:
            date_range = f"{d_from} through {d_to}"
        elif d_from:
            date_range = f"{d_from} to the date of this request"
        elif d_to:
            date_range = f"through {d_to}"
        else:
            date_range = "No date limit given; please contact me if a date range would speed processing."
        fee = []
        if case["fee_cap"]:
            fee.append(f"I agree to pay reasonable fees up to ${case['fee_cap']}. Please contact me before "
                       "incurring any fees above that amount.")
        else:
            fee.append("Please contact me before incurring any fees.")
        if case["fee_waiver_reason"]:
            fee.append(f"I request a waiver or reduction of fees: {case['fee_waiver_reason']}")
        block = [case["requester_name"], case["requester_address"], case["requester_email"], case["requester_phone"]]
        filing = self.one("SELECT submitted_on FROM filings WHERE case_id=? AND kind='request' AND state IN"
                          " ('sent','recorded') ORDER BY id LIMIT 1", (case["id"],))
        receipt = self.one("SELECT event_date FROM events WHERE case_id=? AND kind='receipt' ORDER BY id DESC LIMIT 1",
                           (case["id"],))
        response = self.active_deadline(case["id"], "response")
        notice = self.one("SELECT event_date FROM events WHERE case_id=? AND kind IN ('determination','no_response')"
                          " ORDER BY id DESC LIMIT 1", (case["id"],))
        receipt_line = (f"Your office's receipt was recorded as {receipt['event_date']}"
                        + (f", so a response was due by {response['due_on']}." if response and response["due_on"] else ".")
                        if receipt else "I have not received an acknowledgment of receipt.")
        return {
            "title": case["title"], "token": case["token"], "agency_name": agency["name"],
            "agency_role": agency["role"], "description": case["description"], "date_range": date_range,
            "record_format": case["record_format"], "fee_paragraph": "\n".join(fee),
            "requester_block": "\n".join(x for x in block if x),
            "filed_on": filing["submitted_on"] if filing else "[date filed]",
            "receipt_line": receipt_line,
            "notice_on": notice["event_date"] if notice else "[date of notice]",
        }

    def create_draft(self, case_id: int, kind: str) -> int:
        if kind not in DRAFT_KINDS:
            raise ValidationError({"kind": "Unknown draft type."})
        existing = self.one("SELECT id FROM drafts WHERE case_id=? AND kind=? AND status='editing'", (case_id, kind))
        if existing:
            return existing["id"]
        case = self.case(case_id)
        pack = get_pack(case["jurisdiction"])
        agency = self.agency(case["agency_id"])
        vars_ = self.template_vars(case)
        tkind = "followup" if kind == "reply" else kind
        subject = Template(pack["templates"][f"{tkind}_subject"]).safe_substitute(vars_)
        body = Template(pack["templates"][f"{tkind}_body"]).safe_substitute(vars_)
        if kind == "reply":
            subject = f"Re: {case['title']} [{case['token']}]"
            body = f"To {agency['name']}:\n\n[Your reply]\n\n{vars_['requester_block']}\n"
        to_addr = agency["appeal_email"] if kind == "appeal" else agency["submission_email"]
        now = utcnow()
        cur = self.db.execute(
            "INSERT INTO drafts (case_id, kind, to_addr, subject, body, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (case_id, kind, to_addr, subject, body, now, now))
        self.db.commit()
        return cur.lastrowid

    def draft(self, draft_id: int):
        return self.one("SELECT * FROM drafts WHERE id=?", (draft_id,))

    def drafts(self, case_id: int):
        return self.all("SELECT * FROM drafts WHERE case_id=? ORDER BY id", (case_id,))

    def update_draft(self, draft_id: int, form: dict) -> None:
        d = self.draft(draft_id)
        if not d:
            raise ValidationError({"draft": "Unknown draft."})
        if d["status"] != "editing":
            raise ValidationError({"draft": "This draft was already filed and is locked."})
        to_addr = (form.get("to_addr") or "").strip()
        subject = (form.get("subject") or "").strip()
        body = (form.get("body") or "").replace("\r\n", "\n")
        errors = {}
        if to_addr and not valid_email(to_addr):
            errors["to_addr"] = "Enter one valid email address, or leave blank for a manual handoff."
        if not subject or len(subject) > 250 or "\n" in subject:
            errors["subject"] = "Subject is required (one line, up to 250 characters)."
        if len(body.strip()) < 20:
            errors["body"] = "The body is too short."
        valid_ids = {r["id"] for r in self.case_evidence(d["case_id"])}
        ids = sorted({int(x) for x in form.get("attachment_ids", []) if str(x).isdigit()})
        if any(i not in valid_ids for i in ids):
            errors["attachment_ids"] = "Attachments must be evidence from this case."
        if errors:
            raise ValidationError(errors)
        self.db.execute("UPDATE drafts SET to_addr=?, subject=?, body=?, attachment_ids=?, updated_at=? WHERE id=?",
                        (to_addr, subject, body, json.dumps(ids), utcnow(), draft_id))
        self.db.commit()

    def save_draft_copy(self, draft_id: int, actor: str = "ui") -> int:
        d = self.draft(draft_id)
        text = self.draft_text(draft_id).encode("utf-8")
        eid = self.add_evidence(d["case_id"], text, f"{d['kind']}-draft-{draft_id}.txt", "text/plain; charset=utf-8",
                                "draft_copy", "draft", commit=False)
        self._event(d["case_id"], "draft_copy_saved", self.today(),
                    f"{DRAFT_KINDS[d['kind']]} draft copy saved (sha256 {sha256(text)[:12]}…)", evidence_id=eid,
                    actor=actor)
        self.db.commit()
        return eid

    def draft_text(self, draft_id: int) -> str:
        p = self.preview(draft_id)
        lines = [f"To: {p['to'] or '(manual handoff - see agency route)'}", f"Subject: {p['subject']}"]
        if p["attachments"]:
            lines.append("Attachments: " + ", ".join(f"{a['filename']} (sha256 {a['sha256']})" for a in p["attachments"]))
        return "\n".join(lines) + "\n\n" + p["body"]

    def preview(self, draft_id: int) -> dict:
        d = self.draft(draft_id)
        case = self.case(d["case_id"])
        agency = self.agency(case["agency_id"])
        ids = json.loads(d["attachment_ids"])
        atts = [dict(r) for r in self.all(
            f"SELECT id, filename, sha256, size, content_type, kind FROM evidence WHERE id IN ({','.join('?' * len(ids))})",
            ids)] if ids else []
        from_addr = self.cfg.mail_from or case["requester_email"] or "sandbox@records-hawk.invalid"
        reply_to = plus_address(from_addr, case["token"]) if self.cfg.plus_addressing else ""
        content = {"from": from_addr, "reply_to": reply_to, "to": d["to_addr"], "subject": d["subject"],
                   "body": d["body"], "attachments": [a["sha256"] for a in atts]}
        blockers, warnings = [], []
        if d["status"] != "editing":
            blockers.append("This draft has already been filed.")
        if not d["to_addr"]:
            blockers.append("No recipient email. Use the manual handoff, or add the official address.")
        if d["kind"] == "request" and agency["submission_method"] != "email":
            blockers.append(f"The agency route is '{SUBMISSION_METHODS[agency['submission_method']]}'. "
                            "Use the manual handoff and record the confirmation.")
        if d["kind"] == "appeal":
            if case["jurisdiction"] == "us-nj":
                blockers.append("Complete and submit the GRC's official complaint through the manual handoff.")
            elif agency["appeal_method"] != "email":
                blockers.append("The appeal route is not email. Use the manual handoff to the appeal body.")
        if d["kind"] == "request" and agency["form_required"] and not any(a["kind"] == "official_form" for a in atts):
            blockers.append("This agency requires its official form. Download it from the official link, complete "
                            "and sign it yourself, upload it as 'Completed official form', then attach it.")
        if sum(a["size"] for a in atts) > self.cfg.max_outbound_bytes:
            blockers.append("Attachments exceed the outbound size limit.")
        if self.cfg.mail_mode == "live" and not self.cfg.smtp_ready():
            blockers.append("Live mail mode is set but SMTP settings are incomplete (see Settings).")
        if agency["synthetic"] and self.cfg.smtp_ready():
            blockers.append("Synthetic demo agencies cannot be emailed while live SMTP is configured.")
        if case["token"] not in d["subject"]:
            warnings.append(f"The subject no longer contains {case['token']}; replies may need manual linking.")
        if self.agency_stale(agency):
            warnings.append("The agency route was verified more than a year ago; re-check the official source.")
        if agency["synthetic"]:
            warnings.append("Synthetic demo agency: .example addresses never reach a real agency.")
        return {**content, "attachment_rows": atts, "attachments": atts, "hash": sha256(
            json.dumps(content, sort_keys=True).encode()), "blockers": blockers, "warnings": warnings,
            "transport": "live SMTP" if self.cfg.smtp_ready() else "sandbox (local outbox only, nothing is sent)",
            "draft": d, "case": case, "agency": agency}

    # ---- status / queues --------------------------------------------------
    def next_action(self, case) -> dict:
        cid = case["id"]
        amb = self.one("SELECT id FROM filings WHERE case_id=? AND state IN ('ambiguous','sending','failed')", (cid,))
        if amb:
            return {"text": "Resolve the unfinished send before doing anything else", "anchor": "filings", "urgent": True}
        st = case["status"]
        resp = self.active_deadline(cid, "response")
        appeal = self.active_deadline(cid, "appeal")
        today = self.today()
        if st == "draft":
            return {"text": "Review the request draft, then file it by email or manual handoff", "anchor": "drafts"}
        if st == "filed":
            return {"text": "Record the agency's receipt date to start the response clock", "anchor": "events"}
        if st in ("awaiting_response", "extended") and resp and resp["due_on"]:
            if date.fromisoformat(resp["due_on"]) < today:
                return {"text": f"Response overdue since {resp['due_on']}: send a follow-up or record a deemed denial",
                        "anchor": "events", "urgent": True}
            return {"text": f"Wait for the response (estimated due {resp['due_on']})", "anchor": "deadlines"}
        if st == "fee_pending":
            return {"text": "Decide on the fee estimate (accept, narrow, seek waiver, decline)", "anchor": "events"}
        if st == "clarification":
            return {"text": "Answer the clarification request (draft a reply)", "anchor": "drafts"}
        if st in ("partial", "denied", "no_response"):
            if appeal and appeal["due_on"]:
                return {"text": f"Prepare the appeal (estimated deadline {appeal['due_on']}) or close the case",
                        "anchor": "deadlines", "urgent": date.fromisoformat(appeal["due_on"]) <= today + timedelta(days=5)}
            if appeal:
                return {"text": "Enter the appeal deadline stated in the determination letter", "anchor": "events",
                        "urgent": True}
            return {"text": "Decide on next steps (appeal or close)", "anchor": "events"}
        if st in ("granted", "records_received", "appeal_decided"):
            return {"text": "Review the records and close the case when complete", "anchor": "close"}
        if st == "appeal_filed":
            return {"text": "Await the appeal decision", "anchor": "events"}
        if st == "closed":
            return {"text": "Closed", "anchor": "timeline"}
        return {"text": "Review the case", "anchor": "timeline"}

    def close_case(self, case_id: int, reason: str, note: str, acknowledge_open: bool, actor: str = "ui") -> None:
        case = self.case(case_id)
        errors = {}
        if case["status"] == "closed":
            errors["reason"] = "Case is already closed."
        if reason not in CLOSE_REASONS:
            errors["reason"] = "Choose a closing reason."
        if reason == "other" and not note.strip():
            errors["note"] = "Explain the reason."
        open_dl = [d for d in self.deadlines(case_id) if d["due_on"] and date.fromisoformat(d["due_on"]) >= self.today()]
        if open_dl and not acknowledge_open:
            errors["acknowledge_open"] = ("Open deadlines remain (" + ", ".join(f"{d['kind']} {d['due_on']}" for d in open_dl)
                                          + "). Confirm that you are closing anyway.")
        if self.one("SELECT 1 FROM filings WHERE case_id=? AND state IN ('sending','ambiguous')", (case_id,)):
            errors["reason"] = "Resolve the ambiguous or in-progress send first."
        if errors:
            raise ValidationError(errors)
        self.db.execute("UPDATE deadlines SET active=0, superseded_reason='Case closed' WHERE case_id=? AND active=1",
                        (case_id,))
        self.db.execute("UPDATE reminders SET status='done', resolved_at=? WHERE case_id=? AND status='open'",
                        (utcnow(), case_id))
        self._event(case_id, "closed", self.today(), f"{CLOSE_REASONS[reason]}. {note}".strip(), {"reason": reason},
                    actor=actor)
        self.db.execute("UPDATE cases SET status='closed', close_reason=?, closed_at=? WHERE id=?",
                        (reason, utcnow(), case_id))
        self.db.commit()

    def add_closure(self, day: str, jurisdiction: str, note: str) -> None:
        errors = {}
        if not parse_date(day):
            errors["day"] = "Use YYYY-MM-DD."
        if jurisdiction != "*" and jurisdiction not in all_packs():
            errors["jurisdiction"] = "Choose a jurisdiction or all."
        if not note.strip():
            errors["note"] = "Describe the closure (e.g. 'State holiday: Good Friday')."
        if errors:
            raise ValidationError(errors)
        self.db.execute("INSERT OR REPLACE INTO closures (day, jurisdiction, note) VALUES (?,?,?)",
                        (day, jurisdiction, note.strip()))
        self.db.commit()


def plus_address(addr: str, token: str) -> str:
    local, _, domain = addr.partition("@")
    return f"{local}+{token.lower()}@{domain}" if domain else addr
