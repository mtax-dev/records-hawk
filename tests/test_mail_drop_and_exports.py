import io
import json
import zipfile

from records_hawk.cli import main
from records_hawk.export import export_case, verify_bundle
from records_hawk.mail import SandboxTransport, file_by_email
from records_hawk.mail_drop import import_drop
from records_hawk.pilot import pilot_report
from records_hawk.reply_suggestions import suggest_events
from records_hawk.seed import make_email
from records_hawk.web import create_app


def test_mail_drop_matches_original_headers_and_survives_retries(hawk, new_case):
    case_id, draft_id = new_case()
    file_by_email(hawk, draft_id, hawk.preview(draft_id)["hash"], True)
    message_id = hawk.one("SELECT message_id FROM filings WHERE case_id=?", (case_id,))["message_id"]
    original = make_email(
        "records@agency.example", "requester@sample.example", "Agency acknowledgment",
        "We received your request on 2026-11-23. Tracking number: ABC-2026-42.",
        in_reply_to=message_id, attachments=[("bid.csv", b"lot,bid\n1,125\n", "text/csv")],
    )
    drop = hawk.cfg.data_dir / "email"
    drop.mkdir()
    temporary = drop / "reply.part"
    temporary.write_bytes(original)
    assert import_drop(hawk, drop) == {}
    temporary.rename(drop / "reply.eml")
    (drop / "empty.eml").touch()
    assert import_drop(hawk, drop) == {"matched": 1, "rejected": 1}
    (drop / "retried.EML").write_bytes(original)
    assert import_drop(hawk, drop) == {"duplicate": 1}
    assert len(list((drop / "processed").iterdir())) == 2
    assert len(list((drop / "rejected").iterdir())) == 1
    assert hawk.one("SELECT COUNT(*) n FROM messages")["n"] == 1


def test_mail_drop_worker_entry_point(hawk, capsys):
    drop = hawk.cfg.data_dir / "inbound"
    drop.mkdir()
    (drop / "unmatched.eml").write_bytes(make_email(
        "officer@agency.example", "requester@sample.example", "Question", "What records did you need?",
    ))
    assert main(["--data-dir", str(hawk.cfg.data_dir), "worker", "--no-imap",
                 "--mail-drop", str(drop), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mail_drop"] == {"review": 1}


def test_suggestions_ignore_quoted_or_ambiguous_values():
    body = (
        "Your request was received on Nov. 23, 2026. Your tracking number is FOIA-1234.\n"
        "The fee estimate is $15.50.\nWe are extending the response deadline until December 10, 2026.\n"
        "On Monday, Sample Requester wrote:\nTracking number: FOIA-9999."
    )
    suggestions = {item.kind: item.value for item in suggest_events(body)}
    assert suggestions == {
        "receipt": "2026-11-23", "acknowledgement": "FOIA-1234",
        "fee_estimate": "15.50", "extension": "2026-12-10",
    }
    assert suggest_events(body, auto_reply=True) == []
    assert suggest_events("Fee estimate: $15. Fee estimate: $25.") == []
    assert suggest_events("We received your payment on 2026-12-03.") == []


def test_suggested_event_updates_only_on_confirm_and_keeps_evidence(hawk, new_case):
    case_id, draft_id = new_case()
    file_by_email(hawk, draft_id, hawk.preview(draft_id)["hash"], True)
    msg_id = hawk.one("SELECT message_id FROM filings WHERE case_id=?", (case_id,))["message_id"]
    raw = make_email("records@agency.example", "requester@sample.example", "Reply",
                     "We received your request on 2026-11-23.", in_reply_to=msg_id)
    from records_hawk.inbound import import_raw
    message_id = import_raw(hawk, raw)["message"]
    client = create_app(hawk).test_client()
    assert b"Suggested details to review" in client.get(f"/messages/{message_id}").data
    review_url = f"/cases/{case_id}/event?kind=receipt&message={message_id}&suggested=1"
    page = client.get(review_url)
    assert b'2026-11-23' in page.data and b"Check the suggested value" in page.data
    assert hawk.active_deadline(case_id, "response") is None
    with client.session_transaction() as session:
        token = session["csrf"]
    assert client.post(review_url, data={"csrf_token": token, "kind": "receipt",
                                        "event_date": "2026-11-23", "receipt_basis": "agency_ack"}).status_code == 302
    assert hawk.active_deadline(case_id, "response")
    message = hawk.one("SELECT evidence_id FROM messages WHERE id=?", (message_id,))
    event = hawk.one("SELECT evidence_id FROM events WHERE kind='receipt' AND case_id=?", (case_id,))
    assert event["evidence_id"] == message["evidence_id"]


def test_handoff_and_released_record_index_match_original_files(hawk, new_case):
    case_id, draft_id = new_case("us-federal", submission_method="portal", portal_url="https://portal.example")
    body = b"vendor,total\nExample Inc.,1234\n"
    eid = hawk.upload_evidence(case_id, "bids.csv", body, "text/csv", "records")
    client = create_app(hawk).test_client()
    assert b"Index this released record" in client.get(f"/evidence/{eid}").data
    with client.session_transaction() as session:
        token = session["csrf"]
    assert client.post(f"/evidence/{eid}/tag", data={
        "csrf_token": token, "record_type": "bid_tabulation", "locator": "row 2",
    }).status_code == 302
    handoff = client.get(f"/drafts/{draft_id}/handoff.json").json
    assert handoff["format"] == "records-hawk-handoff/1"
    assert handoff["route"]["portal_url"] == "https://portal.example"
    assert handoff["draft"]["text"] == hawk.draft(draft_id)["body"]
    index = client.get(f"/cases/{case_id}/released-records.json").json
    record, = index["records"]
    assert (record["record_type"], record["locator"]) == ("bid_tabulation", "row 2")
    _, bundle = export_case(hawk, case_id)
    assert verify_bundle(bundle) == []
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        prefix = f"records-hawk-{index['case']}/"
        assert archive.read(prefix + record["path"]) == body
        assert json.loads(archive.read(prefix + "released-records.json")) == index


def test_pilot_report_uses_recorded_outcomes_and_excludes_demo(hawk, new_case):
    case_id, draft_id = new_case()
    file_by_email(hawk, draft_id, hawk.preview(draft_id)["hash"], True)
    hawk.upload_evidence(case_id, "award.txt", b"Synthetic award report", "text/plain", "records")
    assert pilot_report(hawk, since=None, include_demo=False)["cases_created"] == 0
    report = pilot_report(hawk, since=None, include_demo=True)
    assert report["cases_created"] == report["cases_with_filing_recorded"] == report["cases_with_released_documents"] == 1
    assert report["median_minutes_to_record_filing"] >= 0


def test_pilot_report_does_not_treat_sandbox_outbox_as_live_filing(hawk, new_case):
    _, draft = new_case(synthetic="")
    hawk._transport = SandboxTransport(hawk.cfg.outbox_dir)
    file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)
    report = pilot_report(hawk, since=None, include_demo=False)
    assert report["cases_created"] == 1 and report["cases_with_filing_recorded"] == 0
