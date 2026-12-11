from datetime import date

import pytest

from records_hawk.config import Config
from records_hawk.deadlines import appeal_deadline
from records_hawk.mail import SMTPTransport, SendError, record_manual_filing
from records_hawk.packs import get_pack
from records_hawk.service import Hawk
from records_hawk.web import create_app


@pytest.mark.parametrize("jurisdiction", ["us-pa", "us-nj"])
def test_missed_deadline_is_the_appeal_anchor(tmp_path, jurisdiction):
    hawk = Hawk(Config(tmp_path), today=lambda: date(2026, 12, 11))
    agency = hawk.save_agency({
        "jurisdiction": jurisdiction, "name": "Test Clerk", "submission_method": "portal",
        "portal_url": "https://example.test/submit", "source_url": "https://example.test/records",
        "verified_on": "2026-12-01", "attest": "on",
    })
    case = hawk.create_case({
        "jurisdiction": jurisdiction, "agency_id": str(agency), "title": "Meeting minutes",
        "requester_name": "Example User", "requester_email": "tester@example.test",
        "description": "Approved minutes from five meetings.",
    })
    draft = hawk.drafts(case)[0]["id"]
    record_manual_filing(hawk, draft, {
        "method": "portal", "submitted_on": "2026-11-20", "confirmation": "TEST-001",
    }, None)
    hawk.record_event(case, "receipt", {"event_date": "2026-11-20", "receipt_basis": "portal"})
    response_due = date.fromisoformat(hawk.active_deadline(case, "response")["due_on"])
    hawk.record_event(case, "no_response", {"event_date": "2026-12-09"})
    expected, _ = appeal_deadline(get_pack(jurisdiction), hawk.calendar(jurisdiction), response_due, "test")
    assert hawk.active_deadline(case, "appeal")["due_on"] == expected.isoformat()
    if jurisdiction == "us-nj":
        hawk.record_event(case, "determination", {"event_date": "2026-12-10", "outcome": "denied"})
        assert hawk.active_deadline(case, "appeal")["due_on"] == expected.isoformat()


def test_smtp_handles_the_final_data_response(tmp_path):
    class RejectingSMTP:
        def login(self, *_args):
            return 235, b"authenticated"

        mail = rcpt = lambda self, address: (250, b"accepted")

        def data(self, _wire_bytes):
            return 554, b"transaction rejected"

        def quit(self):
            pass

    smtp = SMTPTransport(Config(tmp_path), smtp_factory=lambda cfg: RejectingSMTP())
    with pytest.raises(SendError) as err:
        smtp.send(b"Subject: test\r\n\r\nFixture\r\n", "operator@example.test", ["clerk@example.test"])
    assert err.value.definite


def test_local_app_rejects_untrusted_host(tmp_path):
    app = create_app(cfg=Config(tmp_path))
    client = app.test_client()
    assert client.get("/", headers={"Host": "elsewhere.example"}).status_code == 403
    assert client.get("/", headers={"Host": "127.0.0.1:5000"}).status_code == 200
    assert client.get("/", headers={"Host": "[::1]:5000"}).status_code == 200
