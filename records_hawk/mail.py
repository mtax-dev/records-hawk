"""Outbound filing: message building, transports and the send state machine.

Filing states: prepared -> sending -> sent | failed (definitely not accepted) | ambiguous (may have been
accepted). Manual handoffs are recorded as state `recorded`. The raw message (with a fixed Message-ID and
Date) is stored as evidence *before* any connection is opened, and every retry sends those exact bytes."""
from __future__ import annotations

import secrets
import smtplib
import sqlite3
import ssl
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, parseaddr
from pathlib import Path

from .evidence import sha256
from .service import (DRAFT_KINDS, FILED_EVENT, Hawk, ValidationError, parse_date, utcnow)

MANUAL_METHODS = {"portal": "Web portal", "mail": "Postal mail", "in_person": "In person", "fax": "Fax",
                  "email_external": "Email sent from my own mail client"}


class SendError(Exception):
    def __init__(self, message: str, definite: bool):
        super().__init__(message)
        self.definite = definite


class SandboxTransport:
    """Default transport: writes the exact bytes to <data>/outbox and never touches the network."""
    name = "sandbox"

    def __init__(self, outbox: Path):
        self.outbox = Path(outbox)

    def send(self, raw: bytes, mail_from: str, rcpt_to: list[str]) -> None:
        self.outbox.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        (self.outbox / f"{stamp}-{sha256(raw)[:12]}.eml").write_bytes(raw)


class SMTPTransport:
    """Authenticated SMTP over implicit TLS (465) or STARTTLS (587). Classifies failures so that only
    outcomes known to be rejected are retryable; anything uncertain after DATA starts is ambiguous."""
    name = "smtp"

    def __init__(self, cfg, smtp_factory=None):
        self.cfg = cfg
        self.smtp_factory = smtp_factory

    def _connect(self):
        ctx = ssl.create_default_context()
        if self.cfg.smtp_security == "ssl":
            return smtplib.SMTP_SSL(self.cfg.smtp_host, self.cfg.smtp_port, timeout=self.cfg.timeout, context=ctx)
        client = smtplib.SMTP(self.cfg.smtp_host, self.cfg.smtp_port, timeout=self.cfg.timeout)
        try:
            client.ehlo()
            client.starttls(context=ctx)
            client.ehlo()
        except Exception:
            client.close()
            raise
        return client

    def send(self, raw: bytes, mail_from: str, rcpt_to: list[str]) -> None:
        phase, client = "connect", None
        try:
            client = (self.smtp_factory or (lambda cfg: self._connect()))(self.cfg)
            phase = "auth"
            client.login(self.cfg.smtp_user, self.cfg.smtp_password)
            phase = "envelope"
            code, resp = client.mail(mail_from)
            if code != 250:
                raise SendError(f"MAIL FROM rejected ({code})", definite=True)
            for rcpt in rcpt_to:
                code, resp = client.rcpt(rcpt)
                if code not in (250, 251):
                    raise SendError(f"RCPT TO rejected ({code})", definite=True)
            phase = "data"
            code, _ = client.data(raw)
            if not 200 <= code < 300:
                raise SendError(f"Message rejected after DATA ({code})", definite=400 <= code < 600)
        except SendError:
            raise
        except smtplib.SMTPResponseException as exc:  # the server answered with a definite error code
            raise SendError(f"{phase}: server replied {exc.smtp_code}", definite=True) from None
        except Exception as exc:  # timeouts, disconnects, TLS errors
            raise SendError(f"{phase}: {type(exc).__name__}", definite=(phase != "data")) from None
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    try:
                        client.close()
                    except Exception:
                        pass


def default_transport(cfg):
    return SMTPTransport(cfg) if cfg.smtp_ready() else SandboxTransport(cfg.outbox_dir)


def make_msgid(token: str, from_addr: str) -> str:
    domain = parseaddr(from_addr)[1].rpartition("@")[2] or "records-hawk.invalid"
    return f"<rh.{token.lower()}.{secrets.token_hex(8)}@{domain}>"


def thread_ids(hawk: Hawk, case_id: int) -> tuple[str, list[str]]:
    """(In-Reply-To, References) for follow-ups so agency replies thread back to the case."""
    refs = [r["message_id"] for r in hawk.all(
        "SELECT message_id FROM filings WHERE case_id=? AND message_id IS NOT NULL AND state='sent' ORDER BY id",
        (case_id,))]
    last_in = hawk.one("SELECT message_id FROM messages WHERE case_id=? AND message_id != '' ORDER BY id DESC LIMIT 1",
                       (case_id,))
    if last_in:
        refs.append(last_in["message_id"])
    return (refs[-1] if refs else ""), refs[-10:]


def build_message(hawk: Hawk, preview: dict, message_id: str) -> bytes:
    d = preview["draft"]
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = preview["from"]
    msg["To"] = preview["to"]
    if preview["reply_to"]:
        msg["Reply-To"] = preview["reply_to"]
    msg["Subject"] = preview["subject"]
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg["Message-ID"] = message_id
    if d["kind"] != "request":
        in_reply_to, refs = thread_ids(hawk, d["case_id"])
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = " ".join(refs)
    msg["X-Records-Hawk-Case"] = preview["case"]["token"]
    msg.set_content(preview["body"], cte="quoted-printable")  # readable raw text, safe line lengths
    for att in preview["attachments"]:
        data = hawk.evidence.get(att["sha256"])
        maintype, _, subtype = att["content_type"].split(";")[0].strip().partition("/")
        try:
            msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                               filename=att["filename"])
        except TypeError:
            msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=att["filename"])
    return msg.as_bytes()


def file_by_email(hawk: Hawk, draft_id: int, preview_hash: str, confirmed: bool, actor: str = "ui") -> str:
    """Explicit operator action: prepare and send one draft. Returns the resulting filing state."""
    draft = hawk.draft(draft_id)
    if not draft:
        raise ValidationError({"draft": "Unknown draft."})
    p = hawk.preview(draft_id)
    errors = {}
    if not confirmed:
        errors["confirm"] = "Confirm that you reviewed the exact message and want to send it."
    if preview_hash != p["hash"]:
        errors["preview_hash"] = "The draft changed after you previewed it. Review the updated preview and confirm again."
    if p["blockers"]:
        errors["blockers"] = " ".join(p["blockers"])
    if errors:
        raise ValidationError(errors)
    case = p["case"]
    message_id = make_msgid(case["token"], p["from"])
    raw = build_message(hawk, p, message_id)
    try:
        eid = hawk.add_evidence(case["id"], raw, f"{draft['kind']}-{draft_id}.eml", "message/rfc822",
                                "outbound_email", "outbound", description=f"Message-ID {message_id}", commit=False)
        now = utcnow()
        cur = hawk.db.execute(
            "INSERT INTO filings (case_id, draft_id, kind, method, transport, to_addr, message_id, state,"
            " content_sha256, evidence_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (case["id"], draft_id, draft["kind"], "email", hawk.transport.name, p["to"], message_id, "prepared",
             p["hash"], eid, now, now))
        hawk.db.execute("UPDATE drafts SET status='filed', updated_at=? WHERE id=?", (now, draft_id))
        hawk.db.commit()
    except sqlite3.IntegrityError:
        hawk.db.rollback()
        raise ValidationError({"draft": "This draft already has a filing. Open it to retry or resolve it."})
    return attempt_send(hawk, cur.lastrowid, ("prepared",), actor)


def attempt_send(hawk: Hawk, filing_id: int, allowed: tuple[str, ...], actor: str = "ui") -> str:
    marks = ",".join("?" * len(allowed))
    transport = hawk.transport
    cur = hawk.db.execute(
        f"UPDATE filings SET state='sending', attempts=attempts+1, updated_at=? WHERE id=? AND method='email'"
        f" AND transport=? AND state IN ({marks})", (utcnow(), filing_id, transport.name, *allowed))
    hawk.db.commit()
    if cur.rowcount != 1:  # another request claimed it, or it is not in a sendable state
        raise ValidationError({"filing": "This filing is unavailable for retry with the current mail transport."})
    f = hawk.one("SELECT * FROM filings WHERE id=?", (filing_id,))
    ev = hawk.one("SELECT sha256 FROM evidence WHERE id=?", (f["evidence_id"],))
    raw = hawk.evidence.get(ev["sha256"])
    hdrs = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    mail_from = parseaddr(str(hdrs["From"]))[1]
    error, state = "", "sent"
    try:
        transport.send(raw, mail_from, [f["to_addr"]])
    except SendError as exc:
        state, error = ("failed" if exc.definite else "ambiguous"), str(exc)
    except Exception as exc:  # unknown transport failure: never assume it was not delivered
        state, error = "ambiguous", type(exc).__name__
    today = hawk.today().isoformat()
    hawk.db.execute("UPDATE filings SET state=?, last_error=?, submitted_on=?, updated_at=? WHERE id=?",
                    (state, error, today if state == "sent" else None, utcnow(), filing_id))
    if state == "sent":
        sandbox = f["transport"] == "sandbox"
        summary = (f"{'SANDBOX (written to local outbox, NOT delivered)' if sandbox else 'Sent via ' + f['transport']}"
                   f" to {f['to_addr']}; Message-ID {f['message_id']}")
        _after_filed(hawk, f, summary, f["evidence_id"], actor)
    elif state == "failed":
        hawk._event(f["case_id"], "send_failed", hawk.today(), f"Not delivered: {error}. Safe to retry.",
                    {"filing_id": filing_id}, actor=actor)
    else:
        hawk._event(f["case_id"], "send_ambiguous", hawk.today(),
                    f"Outcome unknown ({error}). The agency may have received it. Check your Sent folder before "
                    "resending.", {"filing_id": filing_id}, actor=actor)
    hawk.db.commit()
    return state


def _after_filed(hawk: Hawk, filing, summary: str, evidence_id: int | None, actor: str) -> None:
    kind = filing["kind"]
    hawk._event(filing["case_id"], FILED_EVENT[kind], hawk.today(), summary,
                {"filing_id": filing["id"], "message_id": filing["message_id"] or ""}, evidence_id, actor)
    case = hawk.case(filing["case_id"])
    if kind == "request" and case["status"] == "draft":
        hawk._set_status(case["id"], "filed")
    elif kind == "appeal":
        hawk._set_status(case["id"], "appeal_filed")
        hawk._retire_deadline(case["id"], "appeal", "Appeal filed")


def retry_filing(hawk: Hawk, filing_id: int, actor: str = "ui") -> str:
    return attempt_send(hawk, filing_id, ("failed",), actor)


def resolve_ambiguous(hawk: Hawk, filing_id: int, action: str, note: str, confirm_text: str,
                      actor: str = "ui") -> str:
    f = hawk.one("SELECT * FROM filings WHERE id=?", (filing_id,))
    if not f or f["state"] != "ambiguous":
        raise ValidationError({"filing": "Only ambiguous filings can be resolved."})
    if action == "resend":
        if confirm_text.strip() != "RESEND":
            raise ValidationError({"confirm_text": "Type RESEND to accept that the agency may receive two copies."})
        hawk._event(f["case_id"], "ambiguous_resolved", hawk.today(),
                    f"Operator authorized resend with the same Message-ID. {note}".strip(), {"filing_id": filing_id},
                    actor=actor)
        hawk.db.commit()
        return attempt_send(hawk, filing_id, ("ambiguous",), actor)
    if not note.strip():
        raise ValidationError({"note": "Explain how you checked (e.g. 'found in Sent folder', 'bounce received')."})
    if action == "confirm_sent":
        hawk.db.execute("UPDATE filings SET state='sent', submitted_on=?, updated_at=? WHERE id=?",
                        (hawk.today().isoformat(), utcnow(), filing_id))
        hawk._event(f["case_id"], "ambiguous_resolved", hawk.today(), f"Operator confirmed delivery: {note}",
                    {"filing_id": filing_id}, actor=actor)
        _after_filed(hawk, f, f"Delivery confirmed by operator; Message-ID {f['message_id']}", f["evidence_id"], actor)
    elif action == "confirm_not_sent":
        hawk.db.execute("UPDATE filings SET state='failed', updated_at=? WHERE id=?", (utcnow(), filing_id))
        hawk._event(f["case_id"], "ambiguous_resolved", hawk.today(), f"Operator confirmed not delivered: {note}",
                    {"filing_id": filing_id}, actor=actor)
    else:
        raise ValidationError({"action": "Unknown action."})
    hawk.db.commit()
    return hawk.one("SELECT state FROM filings WHERE id=?", (filing_id,))["state"]


def record_manual_filing(hawk: Hawk, draft_id: int, form: dict, upload: tuple | None, actor: str = "ui") -> int:
    """Operator filed outside the app (portal, mail, own email client). Captures the exact text and proof."""
    draft = hawk.draft(draft_id)
    if not draft:
        raise ValidationError({"draft": "Unknown draft."})
    existing = hawk.one("SELECT * FROM filings WHERE draft_id=?", (draft_id,))
    errors = {}
    if draft["status"] != "editing" and not (existing and existing["state"] == "failed"):
        errors["draft"] = "This draft was already filed."
    if existing and existing["state"] in ("sending", "ambiguous", "prepared"):
        errors["draft"] = "Resolve the email send for this draft first."
    submitted = parse_date(form.get("submitted_on"))
    if not submitted or submitted > hawk.today():
        errors["submitted_on"] = "Enter the date you submitted it (not in the future)."
    method = form.get("method", "")
    if method not in MANUAL_METHODS:
        errors["method"] = "Choose how you submitted it."
    confirmation = (form.get("confirmation") or "").strip()
    has_file = bool(upload and upload[1])
    if not confirmation and not has_file:
        errors["confirmation"] = "Enter the confirmation/tracking number or upload the confirmation."
    if has_file and len(upload[1]) > hawk.cfg.max_attachment_bytes:
        errors["file"] = "File is too large."
    if errors:
        raise ValidationError(errors)
    p = hawk.preview(draft_id)
    text = hawk.draft_text(draft_id).encode("utf-8")
    case_id = draft["case_id"]
    snap = hawk.add_evidence(case_id, text, f"{draft['kind']}-{draft_id}-as-submitted.txt", "text/plain; charset=utf-8",
                             "draft_copy", "manual_filing", description="Text as submitted", commit=False)
    conf_eid = None
    if has_file:
        conf_eid = hawk.add_evidence(case_id, upload[1], upload[0], upload[2], "confirmation", "upload",
                                     description=f"{MANUAL_METHODS[method]} confirmation", commit=False)
    now = utcnow()
    if existing:
        hawk.db.execute("UPDATE filings SET method='manual', transport=?, state='recorded', confirmation=?,"
                        " submitted_on=?, evidence_id=?, updated_at=? WHERE id=?",
                        (method, confirmation, submitted.isoformat(), snap, now, existing["id"]))
        filing_id = existing["id"]
    else:
        filing_id = hawk.db.execute(
            "INSERT INTO filings (case_id, draft_id, kind, method, transport, state, content_sha256, evidence_id,"
            " confirmation, submitted_on, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (case_id, draft_id, draft["kind"], "manual", method, "recorded", p["hash"], snap, confirmation,
             submitted.isoformat(), now, now)).lastrowid
    hawk.db.execute("UPDATE drafts SET status='filed', updated_at=? WHERE id=?", (now, draft_id))
    f = hawk.one("SELECT * FROM filings WHERE id=?", (filing_id,))
    summary = f"{DRAFT_KINDS[draft['kind']]} submitted manually ({MANUAL_METHODS[method]})" + (
        f"; confirmation: {confirmation}" if confirmation else "")
    kind = draft["kind"]
    hawk._event(case_id, FILED_EVENT[kind], submitted, summary,
                {"filing_id": filing_id, "confirmation_evidence": conf_eid}, conf_eid or snap, actor)
    case = hawk.case(case_id)
    if kind == "request" and case["status"] == "draft":
        hawk._set_status(case_id, "filed")
    elif kind == "appeal":
        hawk._set_status(case_id, "appeal_filed")
        hawk._retire_deadline(case_id, "appeal", "Appeal filed")
    hawk.db.commit()
    return filing_id


def reconcile_stale(hawk: Hawk, minutes: int = 15) -> int:
    """A filing stuck in `sending` (process killed mid-send) becomes ambiguous; it is never resent silently."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    rows = hawk.all("SELECT * FROM filings WHERE state='sending' AND updated_at < ?", (cutoff,))
    for f in rows:
        hawk.db.execute("UPDATE filings SET state='ambiguous', last_error='interrupted during send', updated_at=?"
                        " WHERE id=? AND state='sending'", (utcnow(), f["id"]))
        hawk._event(f["case_id"], "send_ambiguous", hawk.today(),
                    "Send was interrupted; outcome unknown. Check your Sent folder before resending.",
                    {"filing_id": f["id"]}, actor="worker")
    hawk.db.commit()
    return len(rows)


def filings(hawk: Hawk, case_id: int | None = None, states: tuple[str, ...] | None = None):
    sql, args = "SELECT f.*, c.token, c.title FROM filings f JOIN cases c ON c.id=f.case_id WHERE 1=1", []
    if case_id:
        sql += " AND f.case_id=?"
        args.append(case_id)
    if states:
        sql += f" AND f.state IN ({','.join('?' * len(states))})"
        args += list(states)
    return hawk.all(sql + " ORDER BY f.id", args)


__all__ = ["SendError", "SandboxTransport", "SMTPTransport", "file_by_email", "retry_filing", "resolve_ambiguous",
           "record_manual_filing", "reconcile_stale", "filings", "MANUAL_METHODS"]
