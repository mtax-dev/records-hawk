"""Inbound mail: .eml import and IMAP sync with exact correlation.

Rules: raw bytes are always stored first (even if parsing fails); a message attaches to a case only via
In-Reply-To/References matching a stored Message-ID, or an explicit case token in the subject or a
plus-address. Anything ambiguous, unknown or addressed to an unknown mailbox goes to the review queue.
HTML is converted to plain text and never rendered; links are never fetched; nothing in a reply is executed."""
from __future__ import annotations

import imaplib
import re
import ssl
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser

from .evidence import safe_filename, sha256
from .service import Hawk, ValidationError, utcnow

TOKEN_SUBJECT_RE = re.compile(r"\bRH-([A-Z2-9]{6})\b", re.I)
TOKEN_PLUS_RE = re.compile(r"\+rh-([a-z2-9]{6})@", re.I)
MSGID_RE = re.compile(r"<[^<>\s]+>")
MAX_BODY_CHARS = 200_000


def _hdr(msg, name: str) -> str:
    try:
        value = msg.get(name)
        return str(value) if value is not None else ""
    except Exception:  # malformed header: fall back to the raw value
        for k, v in getattr(msg, "_headers", []):
            if k.lower() == name.lower():
                return str(v)
        return ""


def _addresses(msg, *names: str) -> list[str]:
    values = [_hdr(msg, n) for n in names]
    return [a.lower() for _, a in getaddresses([v for v in values if v]) if "@" in a]


def normalize_address(addr: str) -> str:
    local, _, domain = addr.lower().partition("@")
    return f"{local.split('+', 1)[0]}@{domain}"


class _TextOnly(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "table", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _TextOnly()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.out)).strip()


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", "replace")


def parse_message(raw: bytes, max_attachment: int) -> dict:
    out = {"message_id": "", "in_reply_to": "", "refs": "", "subject": "", "from": "", "to": [], "date": "",
           "body": "", "attachments": [], "skipped": [], "auto_reply": False, "error": ""}
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:
        out["error"] = f"Unparseable message: {type(exc).__name__}"
        return out
    ids = MSGID_RE.findall(_hdr(msg, "Message-ID"))
    out["message_id"] = ids[0] if ids else ""
    out["in_reply_to"] = " ".join(MSGID_RE.findall(_hdr(msg, "In-Reply-To")))
    out["refs"] = " ".join(MSGID_RE.findall(_hdr(msg, "References")))
    out["subject"] = _hdr(msg, "Subject")[:500]
    sender = _addresses(msg, "From")
    out["from"] = sender[0] if sender else _hdr(msg, "From")[:200]
    out["to"] = _addresses(msg, "To", "Cc", "Delivered-To", "X-Original-To")
    out["date"] = _hdr(msg, "Date")[:100]
    auto = _hdr(msg, "Auto-Submitted").lower()
    out["auto_reply"] = bool((auto and auto != "no") or msg.get_content_type() == "multipart/report"
                             or _hdr(msg, "X-Autoreply") or out["from"].startswith(("mailer-daemon@", "postmaster@")))
    plain = html = None
    try:
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            disp = part.get_content_disposition()
            fname = part.get_filename()
            if fname or disp == "attachment" or not ctype.startswith("text/"):
                data = part.get_payload(decode=True) or b""
                name = safe_filename(fname, default=f"part-{len(out['attachments']) + 1}.bin")
                if len(data) > max_attachment:
                    out["skipped"].append(f"{name} ({len(data)} bytes) exceeds the size limit; kept only inside the raw .eml")
                elif data:
                    out["attachments"].append((name, data, ctype))
            elif ctype == "text/plain" and plain is None:
                plain = _part_text(part)
            elif ctype == "text/html" and html is None:
                html = _part_text(part)
    except Exception as exc:
        out["error"] = f"Partially parsed: {type(exc).__name__}"
    if plain is not None:
        out["body"] = plain
    elif html is not None:
        out["body"] = "[HTML converted to plain text; not rendered]\n\n" + html_to_text(html)
    out["body"] = out["body"][:MAX_BODY_CHARS]
    return out


def known_addresses(hawk: Hawk) -> set[str]:
    known = {normalize_address(a) for a in hawk.cfg.known_addresses()}
    known |= {normalize_address(r["requester_email"]) for r in hawk.all(
        "SELECT DISTINCT requester_email FROM cases WHERE requester_email != ''")}
    return known


def correlate(hawk: Hawk, p: dict) -> tuple[int | None, str]:
    known = known_addresses(hawk)
    if known and not ({normalize_address(a) for a in p["to"]} & known):
        return None, "Not addressed to a configured mailbox; check before linking."
    candidates: dict[int, str] = {}
    ids = sorted(set((p["in_reply_to"] + " " + p["refs"]).split()))
    if ids:
        marks = ",".join("?" * len(ids))
        for r in hawk.all(f"SELECT case_id FROM filings WHERE message_id IN ({marks})", ids):
            candidates.setdefault(r["case_id"], "In-Reply-To/References matches a message we sent")
        for r in hawk.all(f"SELECT case_id FROM messages WHERE message_id IN ({marks}) AND case_id IS NOT NULL"
                          " AND status IN ('matched','linked')", ids):
            candidates.setdefault(r["case_id"], "References earlier correspondence on this case")
    tokens = {f"RH-{t.upper()}" for t in TOKEN_SUBJECT_RE.findall(p["subject"])}
    tokens |= {f"RH-{t.upper()}" for a in p["to"] for t in TOKEN_PLUS_RE.findall(a)}
    if tokens:
        marks = ",".join("?" * len(tokens))
        for r in hawk.all(f"SELECT id FROM cases WHERE token IN ({marks})", sorted(tokens)):
            candidates.setdefault(r["id"], "Case token in subject or address")
    if len(candidates) == 1:
        (case_id, reason), = candidates.items()
        return case_id, reason
    if len(candidates) > 1:
        return None, "Refers to more than one case (" + ", ".join(f"#{c}" for c in sorted(candidates)) + "); link manually."
    if tokens:
        return None, "Contains an unknown case token; link manually."
    return None, "No thread headers or case token matched; link manually."


def import_raw(hawk: Hawk, raw: bytes, source: str = "upload", mailbox: str = "", uid: int | None = None,
               actor: str = "ui") -> dict:
    if not raw:
        raise ValidationError({"file": "Empty file."})
    if len(raw) > hawk.cfg.max_message_bytes:
        raise ValidationError({"file": "Message exceeds the size limit."})
    digest = sha256(raw)
    parsed = parse_message(raw, hawk.cfg.max_attachment_bytes)
    with hawk.db:
        # Check duplicates inside the same write transaction so IMAP and the file drop may overlap.
        hawk.db.execute("BEGIN IMMEDIATE")
        return _store_message(hawk, raw, digest, parsed, source, mailbox, uid, actor)


def _store_message(hawk: Hawk, raw: bytes, digest: str, p: dict, source: str,
                   mailbox: str, uid: int | None, actor: str) -> dict:
    dup = hawk.one("SELECT id, case_id FROM messages WHERE raw_sha256=?", (digest,))
    if dup:
        return {"status": "duplicate", "message": dup["id"], "case_id": dup["case_id"], "reason": "identical bytes"}
    if p["message_id"]:
        dup = hawk.one("SELECT id, case_id FROM messages WHERE message_id=?", (p["message_id"],))
        if dup:
            return {"status": "duplicate", "message": dup["id"], "case_id": dup["case_id"], "reason": "same Message-ID"}
        if hawk.one("SELECT 1 FROM filings WHERE message_id=?", (p["message_id"],)):
            return {"status": "own_outbound", "message": None, "case_id": None, "reason": "copy of a message we sent"}
    case_id, reason = correlate(hawk, p)
    if p["error"]:
        reason = f"{reason} ({p['error']})" if case_id else p["error"] + "; " + reason
    status = "matched" if case_id else "review"
    eid = hawk.add_evidence(case_id, raw, f"inbound-{digest[:12]}.eml", "message/rfc822", "inbound_email", "inbound",
                            description=p["subject"][:200], commit=False)
    for name, data, ctype in p["attachments"]:
        hawk.add_evidence(case_id, data, name, ctype, "attachment", "inbound", parent_id=eid, commit=False)
    body = p["body"]
    if p["skipped"]:
        body = "[Attachments not extracted: " + "; ".join(p["skipped"]) + "]\n\n" + body
    row_id = hawk.db.execute(
        "INSERT INTO messages (case_id, message_id, in_reply_to, refs, subject, from_addr, to_addrs, sent_date,"
        " evidence_id, raw_sha256, source, mailbox, imap_uid, status, match_reason, auto_reply, body_text,"
        " parse_error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (case_id, p["message_id"], p["in_reply_to"], p["refs"], p["subject"], p["from"], ", ".join(p["to"]),
         p["date"], eid, digest, source, mailbox, uid, status, reason, int(p["auto_reply"]), body, p["error"],
         utcnow())).lastrowid
    if case_id:
        note = " Automatic reply or bounce: does not start or change any clock." if p["auto_reply"] else ""
        hawk._event(case_id, "correspondence_received", hawk.today(),
                    f"From {p['from']}: {p['subject']} ({reason}).{note} Classify it in the Inbox.",
                    {"message_id": row_id}, eid, actor)
    return {"status": status, "message": row_id, "case_id": case_id, "reason": reason,
            "attachments": len(p["attachments"]), "skipped": len(p["skipped"])}


def link_message(hawk: Hawk, message_row_id: int, case_id: int, note: str = "", actor: str = "ui") -> None:
    m = hawk.one("SELECT * FROM messages WHERE id=?", (message_row_id,))
    if not m or m["status"] not in ("review", "ignored"):
        raise ValidationError({"message": "Only messages in review can be linked."})
    if not hawk.case(case_id):
        raise ValidationError({"case_id": "Choose a case."})
    hawk.db.execute("UPDATE messages SET case_id=?, status='linked', match_reason=? WHERE id=?",
                    (case_id, f"Linked manually. {note}".strip(), message_row_id))
    hawk.db.execute("UPDATE evidence SET case_id=? WHERE id=? OR parent_id=?", (case_id, m["evidence_id"], m["evidence_id"]))
    hawk._event(case_id, "correspondence_linked", hawk.today(), f"From {m['from_addr']}: {m['subject']}. {note}".strip(),
                {"message_id": message_row_id}, m["evidence_id"], actor)
    hawk.db.commit()


def ignore_message(hawk: Hawk, message_row_id: int, note: str) -> None:
    if not note.strip():
        raise ValidationError({"note": "Say why this message needs no action (e.g. 'spam', 'not about a request')."})
    hawk.db.execute("UPDATE messages SET status='ignored', classified=1, match_reason=? WHERE id=? AND status='review'",
                    (f"Ignored: {note.strip()}", message_row_id))
    hawk.db.commit()


def mark_classified(hawk: Hawk, message_row_id: int) -> None:
    hawk.db.execute("UPDATE messages SET classified=1 WHERE id=?", (message_row_id,))
    hawk.db.commit()


def _default_imap(cfg):
    return imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port, ssl_context=ssl.create_default_context(),
                             timeout=cfg.timeout)


def select_imap_mailbox(client, mailbox: str):
    quoted = '"' + mailbox.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return client.select(quoted, readonly=True)


def _imap_size(client, uid: int) -> int | None:
    status, rows = client.uid("FETCH", str(uid), "(RFC822.SIZE)")
    if status != "OK":
        return None
    for row in rows or ():
        if not isinstance(row, bytes):
            continue
        identifier = re.search(rb"\bUID\s+(\d{1,10})(?=[ )])", row, re.I)
        size = re.search(rb"\bRFC822\.SIZE\s+(\d{1,10})(?=[ )])", row, re.I)
        if identifier and size and int(identifier[1]) == uid:
            return int(size[1])
    return None


def _imap_literal(client, uid: int, item: str) -> bytes | None:
    status, rows = client.uid("FETCH", str(uid), item)
    if status != "OK":
        return None
    return next((part[1] for part in rows or () if isinstance(part, tuple)), None)


def _record_oversize(hawk: Hawk, client, mailbox: str, uidvalidity: str, uid: int, size: int) -> None:
    """Save a recovery notice with a small header preview and leave the original on IMAP."""
    try:
        raw = _imap_literal(client, uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID)]<0.4096>)")
        headers = BytesParser(policy=policy.default).parsebytes((raw or b"")[:4096], headersonly=True)
        subject, message_id = _hdr(headers, "Subject")[:500], _hdr(headers, "Message-ID")[:320]
    except (OSError, imaplib.IMAP4.error):
        subject, message_id = "", ""
    hawk.db.execute(
        "INSERT OR IGNORE INTO imap_oversize (mailbox,uidvalidity,imap_uid,size_bytes,subject,message_id,created_at)"
        " VALUES (?,?,?,?,?,?,?)", (mailbox, uidvalidity, uid, size, subject, message_id, utcnow()),
    )


def imap_sync(hawk: Hawk, limit: int = 200) -> dict:
    cfg = hawk.cfg
    if not hawk.imap_factory and not cfg.imap_ready():
        return {"skipped": "IMAP not configured"}
    mailbox = cfg.imap_mailbox
    client = (hawk.imap_factory or _default_imap)(cfg)
    counts = {"fetched": 0, "matched": 0, "review": 0, "duplicate": 0, "own_outbound": 0, "oversized": 0, "errors": 0}
    try:
        client.login(cfg.imap_user, cfg.imap_password)
        typ, _ = select_imap_mailbox(client, mailbox)
        if typ != "OK":
            raise RuntimeError("cannot select mailbox")
        _, uv = client.response("UIDVALIDITY")
        uidvalidity = (uv[0].decode() if uv and uv[0] else "")
        if not uidvalidity.isascii() or not uidvalidity.isdigit():
            raise RuntimeError("mailbox did not report UIDVALIDITY")
        state = hawk.one("SELECT * FROM imap_state WHERE mailbox=?", (mailbox,))
        last = state["last_uid"] if state and state["uidvalidity"] == uidvalidity else 0
        hawk.db.execute("INSERT INTO imap_state (mailbox, uidvalidity, last_uid) VALUES (?,?,?) ON CONFLICT(mailbox)"
                        " DO UPDATE SET uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid"
                        " WHERE imap_state.uidvalidity != excluded.uidvalidity",
                        (mailbox, uidvalidity, last))
        hawk.db.commit()
        typ, data = client.uid("SEARCH", "UID", f"{last + 1}:*")
        if typ != "OK":
            raise RuntimeError("cannot search mailbox")
        uids = sorted(int(x) for x in (data[0] or b"").split() if int(x) > last)[:limit]
        for uid in uids:
            size = _imap_size(client, uid)
            if size is None or size == 0:
                counts["errors"] += 1
                break
            if size > cfg.max_message_bytes:
                _record_oversize(hawk, client, mailbox, uidvalidity, uid, size)
                counts["oversized"] += 1
            else:
                raw = _imap_literal(client, uid, f"(BODY.PEEK[]<0.{size + 1}>)")
                if raw is None or len(raw) != size:
                    counts["errors"] += 1
                    break  # retry an incomplete message instead of storing partial evidence
                result = import_raw(hawk, raw, source="imap", mailbox=mailbox, uid=uid, actor="worker")
                counts["fetched"] += 1
                counts[result["status"]] = counts.get(result["status"], 0) + 1
            hawk.db.execute("UPDATE imap_state SET last_uid=MAX(last_uid,?) WHERE mailbox=? AND uidvalidity=?",
                            (uid, mailbox, uidvalidity))
            hawk.db.commit()
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return counts
