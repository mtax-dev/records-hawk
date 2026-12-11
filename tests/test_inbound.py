"""Inbound correlation, dedupe, attachments, unsafe content and IMAP idempotency."""
from records_hawk import inbound, mail
from records_hawk.seed import make_email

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
            hits = [u for u in self.messages if u >= start] or [max(self.messages)]  # IMAP returns last UID for n:*
            return "OK", [" ".join(map(str, hits)).encode()]
        uid = int(args[0])
        return "OK", [(f"1 (UID {uid} BODY[] {{1}}".encode(), self.messages[uid]), b")"]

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
