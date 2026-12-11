"""Inbound correlation, dedupe, attachments, unsafe content and IMAP idempotency."""
import re

from records_hawk import inbound, mail
from records_hawk.seed import make_email
from records_hawk.web import create_app

ME = "requester@sample.example"


def filed_case(hawk, new_case):
    case_id, draft = new_case()
    mail.file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)
    mid = hawk.one("SELECT message_id FROM filings WHERE draft_id=?", (draft,))["message_id"]
    return case_id, hawk.case(case_id)["token"], mid


def test_thread_match_attachments_and_duplicates(hawk, new_case):
    case_id, token, mid = filed_case(hawk, new_case)
    raw = make_email("other-address@agency.example", ME, "Fwd: something unrelated", "See attached.",
                     in_reply_to=mid, attachments=[("../../denial letter.pdf", b"%PDF-1.4 x", "application/pdf")])
    res = inbound.import_raw(hawk, raw)
    assert res["status"] == "matched" and res["case_id"] == case_id
    att = hawk.one("SELECT * FROM evidence WHERE source='inbound' AND parent_id IS NOT NULL")
    assert att["filename"] == "denial_letter.pdf" and att["case_id"] == case_id
    assert hawk.evidence.verify(att["sha256"])
    assert inbound.import_raw(hawk, raw)["status"] == "duplicate"
    # Same Message-ID delivered with different bytes (e.g. extra trace header) is still a duplicate.
    assert inbound.import_raw(hawk, b"X-Trace: 2\r\n" + raw)["status"] == "duplicate"
    # A copy of our own outbound message (e.g. synced Sent folder) is not treated as agency mail.
    out = hawk.evidence.get(hawk.one("SELECT sha256 FROM evidence WHERE kind='outbound_email'")["sha256"])
    assert inbound.import_raw(hawk, out)["status"] == "own_outbound"


def test_ambiguous_unknown_and_wrong_mailbox_go_to_review(hawk, new_case):
    c1, t1, _ = filed_case(hawk, new_case)
    c2, t2, _ = filed_case(hawk, new_case)
    two = inbound.import_raw(hawk, make_email("a@agency.example", ME, f"Re: [{t1}] and [{t2}]", "Both requests"))
    assert two["status"] == "review" and "more than one case" in two["reason"]
    none = inbound.import_raw(hawk, make_email("a@agency.example", ME, "Your request", "Call us"))
    assert none["status"] == "review"
    wrong = inbound.import_raw(hawk, make_email("a@agency.example", "someone@else.example", f"Re: [{t1}]", "hi"))
    assert wrong["status"] == "review" and "configured mailbox" in wrong["reason"]
    token = inbound.import_raw(hawk, make_email("new@agency.example", ME, f"New thread about {t2}", "Hello"))
    assert token["status"] == "matched" and token["case_id"] == c2
    inbound.link_message(hawk, none["message"], c1, "phone call confirmed")
    assert hawk.one("SELECT status FROM messages WHERE id=?", (none["message"],))["status"] == "linked"


def test_html_only_is_text_and_auto_reply_flagged(hawk, new_case):
    case_id, token, _ = filed_case(hawk, new_case)
    html = (f"Content-Type: text/html; charset=utf-8\r\nFrom: a@agency.example\r\nTo: {ME}\r\n"
            f"Subject: Re: [{token}]\r\nAuto-Submitted: auto-replied\r\nMessage-ID: <h1@agency.example>\r\n\r\n"
            "<html><head><style>p{}</style></head><body><p>Out of office</p><script>alert(1)</script>"
            "<a href='https://evil.example/x'>click</a></body></html>").encode()
    res = inbound.import_raw(hawk, html)
    m = hawk.one("SELECT * FROM messages WHERE id=?", (res["message"],))
    assert m["auto_reply"] == 1 and "Out of office" in m["body_text"]
    assert "<script" not in m["body_text"] and "alert" not in m["body_text"]
    assert not hawk.deadlines(case_id)  # an auto-reply never starts a clock


def test_malformed_and_oversize(hawk, new_case):
    filed_case(hawk, new_case)
    res = inbound.import_raw(hawk, b"\x00\xff\xfe not an email at all")
    ev = hawk.one("SELECT * FROM evidence WHERE id=(SELECT evidence_id FROM messages WHERE id=?)", (res["message"],))
    assert res["status"] == "review" and hawk.evidence.get(ev["sha256"]) == b"\x00\xff\xfe not an email at all"
    hawk.cfg.max_attachment_bytes = 1200
    big = make_email("a@agency.example", ME, "big", "attached", attachments=[("big.bin", b"x" * 1250, "application/octet-stream")])
    res = inbound.import_raw(hawk, big)
    assert res["skipped"] == 1 and res["attachments"] == 0


class FakeIMAP:
    def __init__(self, messages, uidvalidity=b"7"):
        self.messages, self.uidvalidity = messages, uidvalidity
        self.fetches = []

    def login(self, user, password):
        return "OK", [b""]

    def select(self, mailbox, readonly=False):
        assert readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [self.uidvalidity]

    def uid(self, command, *args):
        if command == "SEARCH":
            start = int(args[1].split(":")[0])
            hits = [u for u in self.messages if u >= start] or ([max(self.messages)] if self.messages else [])
            return "OK", [" ".join(map(str, hits)).encode()]
        uid, item = int(args[0]), args[1]
        self.fetches.append((uid, item))
        raw = self.messages[uid]
        if item == "(RFC822.SIZE)":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
        if "[HEADER.FIELDS" in item:
            raw = raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        bound = re.search(r"<0\.(\d+)>", item)
        assert bound is not None
        raw = raw[:int(bound[1])]
        return "OK", [(f"1 (UID {uid} BODY[]<0> {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        pass


def test_imap_sync_is_idempotent(hawk, new_case):
    case_id, token, mid = filed_case(hawk, new_case)
    msgs = {5: make_email("a@agency.example", ME, "Re: x", "ack", in_reply_to=mid),
            9: make_email("b@agency.example", ME, "hello", "no thread")}
    fake = FakeIMAP(msgs)
    hawk.imap_factory = lambda cfg: fake
    first = inbound.imap_sync(hawk)
    assert first["fetched"] == 2 and first["matched"] == 1 and first["review"] == 1
    assert inbound.imap_sync(hawk)["fetched"] == 0
    fake.uidvalidity = b"8"  # mailbox rebuilt: re-fetch, but hashes prevent duplicate evidence
    again = inbound.imap_sync(hawk)
    assert again["duplicate"] == 2
    assert hawk.one("SELECT COUNT(*) n FROM messages")["n"] == 2


def test_oversize_imap_message_is_flagged_without_blocking_the_next_reply(hawk, new_case):
    case_id, _, mid = filed_case(hawk, new_case)
    large = (b"Subject: Large responsive records\r\nMessage-ID: <large@agency.example>\r\n\r\n"
             + b"x" * hawk.cfg.max_message_bytes)
    reply = make_email("agency@agency.example", ME, "Next case reply", "Agency response", in_reply_to=mid)
    fake = FakeIMAP({12: large, 15: reply})
    hawk.imap_factory = lambda cfg: fake
    result = inbound.imap_sync(hawk)
    assert result["oversized"] == result["matched"] == 1
    assert result["errors"] == 0
    assert not any(uid == 12 and "(BODY.PEEK[]" in query for uid, query in fake.fetches)
    message = hawk.one("SELECT * FROM messages")
    assert message["case_id"] == case_id
    assert hawk.one("SELECT last_uid FROM imap_state")["last_uid"] == 15
    assert inbound.imap_sync(hawk)["oversized"] == 0
    notice = hawk.one("SELECT * FROM imap_oversize")
    assert (notice["imap_uid"], notice["subject"], notice["size_bytes"]) == (12, "Large responsive records", len(large))
    assert notice["message_id"] == "<large@agency.example>"

    client = create_app(hawk).test_client()
    assert b"Large responsive records" in client.get("/inbox").data
    with client.session_transaction() as session:
        token = session["csrf"]
    assert client.post(f"/inbox/oversized/{notice['id']}/acknowledge", data={"csrf_token": token}).status_code == 302
    assert b"Large responsive records" not in client.get("/inbox").data
    assert hawk.one("SELECT acknowledged_at FROM imap_oversize")["acknowledged_at"]


def test_incomplete_imap_literal_is_retried_without_storing_partial_evidence(hawk, new_case):
    _, _, mid = filed_case(hawk, new_case)
    raw = make_email("agency@agency.example", ME, "Agency response", "Record", in_reply_to=mid)

    class ShortBody(FakeIMAP):
        def uid(self, command, *args):
            status, rows = super().uid(command, *args)
            if command == "FETCH" and args[1].startswith("(BODY.PEEK[]"):
                rows = [(rows[0][0], rows[0][1][:-1]), rows[1]]
            return status, rows

    hawk.imap_factory = lambda cfg: ShortBody({12: raw})
    result = inbound.imap_sync(hawk)
    assert result["errors"] == 1 and result["fetched"] == 0
    assert hawk.one("SELECT last_uid FROM imap_state")["last_uid"] == 0
    assert hawk.one("SELECT COUNT(*) n FROM messages")["n"] == 0
    hawk.imap_factory = lambda cfg: FakeIMAP({12: raw})
    assert inbound.imap_sync(hawk)["matched"] == 1
