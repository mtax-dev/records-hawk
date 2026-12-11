"""Send state machine: preview binding, duplicate guard, definite vs ambiguous failures, stale sends."""
import smtplib
import socket

import pytest

from records_hawk import mail
from records_hawk.config import Config
from records_hawk.service import ValidationError


def send(hawk, draft_id):
    return mail.file_by_email(hawk, draft_id, hawk.preview(draft_id)["hash"], True)


def test_send_requires_matching_preview_and_never_duplicates(hawk, transport, new_case):
    case_id, draft = new_case()
    stale_hash = hawk.preview(draft)["hash"]
    d = hawk.draft(draft)
    hawk.update_draft(draft, {"to_addr": d["to_addr"], "subject": d["subject"], "body": d["body"] + "\nEdited."})
    with pytest.raises(ValidationError) as exc:
        mail.file_by_email(hawk, draft, stale_hash, True)
    assert "preview_hash" in exc.value.errors
    with pytest.raises(ValidationError):
        mail.file_by_email(hawk, draft, hawk.preview(draft)["hash"], False)  # no confirmation
    assert send(hawk, draft) == "sent"
    with pytest.raises(ValidationError):
        mail.file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)  # locked, one filing per draft
    assert len(transport.sent) == 1
    assert hawk.case(case_id)["status"] == "filed"
    raw = transport.sent[0][0]
    assert b"Edited." in raw and hawk.case(case_id)["token"].encode() in raw


def test_definite_failure_retries_identical_bytes(hawk, transport, new_case):
    _, draft = new_case()
    transport.script = [mail.SendError("RCPT TO rejected (450)", definite=True)]
    assert send(hawk, draft) == "failed"
    f = hawk.one("SELECT * FROM filings WHERE draft_id=?", (draft,))
    assert mail.retry_filing(hawk, f["id"]) == "sent"
    stored = hawk.evidence.get(hawk.one("SELECT sha256 FROM evidence WHERE id=?", (f["evidence_id"],))["sha256"])
    assert transport.sent == [(stored, "requester@sample.example", ["records@agency.example"])]
    assert f["message_id"].encode() in stored


def test_ambiguous_outcome_blocks_silent_resend(hawk, transport, new_case):
    case_id, draft = new_case()
    transport.script = [mail.SendError("data: TimeoutError", definite=False)]
    assert send(hawk, draft) == "ambiguous"
    f = hawk.one("SELECT * FROM filings WHERE draft_id=?", (draft,))
    with pytest.raises(ValidationError):
        mail.retry_filing(hawk, f["id"])
    with pytest.raises(ValidationError):
        mail.resolve_ambiguous(hawk, f["id"], "resend", "", "yes")
    assert hawk.next_action(hawk.case(case_id))["urgent"]
    with pytest.raises(ValidationError):
        hawk.close_case(case_id, "withdrawn", "", True)
    assert mail.resolve_ambiguous(hawk, f["id"], "resend", "checked Sent folder: absent", "RESEND") == "sent"
    assert len(transport.sent) == 1 and f["message_id"].encode() in transport.sent[0][0]


def test_concurrent_claim_and_interrupted_send(hawk, transport, new_case):
    _, draft = new_case()
    transport.script = [mail.SendError("connect refused", definite=True)]
    send(hawk, draft)
    f = hawk.one("SELECT * FROM filings WHERE draft_id=?", (draft,))
    hawk.db.execute("UPDATE filings SET state='sending', updated_at='2000-01-01T00:00:00+00:00' WHERE id=?", (f["id"],))
    hawk.db.commit()
    with pytest.raises(ValidationError):  # another worker holds it
        mail.retry_filing(hawk, f["id"])
    assert mail.reconcile_stale(hawk) == 1
    assert hawk.one("SELECT state FROM filings WHERE id=?", (f["id"],))["state"] == "ambiguous"
    assert transport.sent == []


def test_required_official_form_must_be_attached(hawk, new_case):
    case_id, draft = new_case("us-nj", form_required="1", form_url="https://www.nj.gov/grc/public/request/")
    assert any("official form" in b for b in hawk.preview(draft)["blockers"])
    eid = hawk.upload_evidence(case_id, "completed form.pdf", b"%PDF-1.4 operator completed", "application/pdf",
                               "official_form")
    d = hawk.draft(draft)
    hawk.update_draft(draft, {"to_addr": d["to_addr"], "subject": d["subject"], "body": d["body"],
                              "attachment_ids": [str(eid)]})
    assert hawk.preview(draft)["blockers"] == []
    assert send(hawk, draft) == "sent"


def test_portal_route_forces_manual_handoff_with_confirmation(hawk, new_case):
    case_id, draft = new_case("us-federal", submission_method="portal", submission_email="",
                              portal_url="https://portal.agency.example")
    assert hawk.preview(draft)["blockers"]
    with pytest.raises(ValidationError):
        mail.record_manual_filing(hawk, draft, {"submitted_on": "2026-11-23", "method": "portal"}, None)
    mail.record_manual_filing(hawk, draft, {"submitted_on": "2026-11-23", "method": "portal",
                                            "confirmation": "FOIA-2026-1"}, None)
    assert hawk.case(case_id)["status"] == "filed"


class FakeSMTP:
    def __init__(self, fail_at=None, exc=None, code=250):
        self.fail_at, self.exc, self.code = fail_at, exc, code

    def _maybe(self, step):
        if self.fail_at == step:
            raise self.exc

    def login(self, user, password):
        self._maybe("login")

    def mail(self, addr):
        return (250, b"ok")

    def rcpt(self, addr):
        return (self.code, b"")

    def data(self, raw):
        self._maybe("data")
        return (250, b"queued")

    def quit(self):
        pass


@pytest.mark.parametrize("fake,definite", [
    (FakeSMTP("login", smtplib.SMTPAuthenticationError(535, b"bad")), True),
    (FakeSMTP(code=550), True),
    (FakeSMTP("data", socket.timeout("timed out")), False),
    (FakeSMTP("data", smtplib.SMTPServerDisconnected("gone")), False),
    (FakeSMTP("data", smtplib.SMTPDataError(554, b"rejected")), True),
])
def test_smtp_failure_classification(tmp_path, fake, definite):
    cfg = Config.from_env(env={"RH_MAIL_MODE": "live", "RH_SMTP_HOST": "smtp.invalid", "RH_SMTP_USER": "u",
                               "RH_SMTP_PASSWORD": "p", "RH_MAIL_FROM": "me@example.org"}, data_dir=tmp_path)
    t = mail.SMTPTransport(cfg, smtp_factory=lambda c: fake)
    with pytest.raises(mail.SendError) as exc:
        t.send(b"Subject: x\r\n\r\nbody", "me@example.org", ["agency@example.org"])
    assert exc.value.definite is definite


def test_smtp_success(tmp_path):
    cfg = Config.from_env(env={}, data_dir=tmp_path)
    mail.SMTPTransport(cfg, smtp_factory=lambda c: FakeSMTP()).send(b"x", "a@example.org", ["b@example.org"])
