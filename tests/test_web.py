"""HTTP integration: CSRF, loopback guard, the full browser workflow, and every page rendering."""
import io
import re
import zipfile
from datetime import date

import pytest

from records_hawk.export import export_case, verify_bundle
from records_hawk.seed import make_email
from records_hawk.web import create_app


@pytest.fixture
def client(hawk):
    app = create_app(hawk)
    app.config["TESTING"] = True
    c = app.test_client()
    c.get("/")
    with c.session_transaction() as s:
        c.csrf = s["csrf"]
    return c


def post(client, url, data=None, **kw):
    return client.post(url, data={"csrf_token": client.csrf, **(data or {})}, **kw)


def test_security_guards(client, hawk):
    assert b"Load synthetic demo data" in client.get("/").data
    assert client.post("/demo/seed", data={}).status_code == 400  # no CSRF token
    assert client.get("/", environ_overrides={"REMOTE_ADDR": "203.0.113.7"}).status_code == 403
    assert client.get("/", headers={"Host": "records.example.com"}).status_code == 403  # DNS rebinding
    resp = client.get("/")
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]


def test_validation_errors_are_visible(client):
    r = post(client, "/agencies/new", {"jurisdiction": "us-pa", "name": "", "submission_method": "email"})
    assert r.status_code == 400
    assert b"Agency name is required." in r.data and b'aria-invalid="true"' in r.data
    assert b"Confirm you copied this route" in r.data


def test_browser_vertical_slice(client, hawk, clock, transport):
    r = post(client, "/agencies/new", {
        "jurisdiction": "us-pa", "name": "Slice Borough (SYNTHETIC)", "role": "Open Records Officer",
        "submission_method": "email", "submission_email": "oro@slice.example", "appeal_method": "manual",
        "appeal_url": "https://www.openrecords.pa.gov/Appeals/HowToFile.cfm",
        "source_url": "https://www.openrecords.pa.gov/RTKL/HowToFile.cfm", "verified_on": "2026-11-20", "attest": "1"})
    assert r.status_code == 302
    agency_id = hawk.agencies()[0]["id"]
    r = post(client, "/cases/new", {
        "jurisdiction": "us-pa", "agency_id": str(agency_id), "title": "Bridge inspection reports",
        "description": "Final bridge inspection reports for the Main Street bridge.", "date_from": "2025-01-01",
        "date_to": "2025-12-31", "fee_cap": "10", "requester_name": "Sample Requester",
        "requester_email": "requester@sample.example"})
    assert r.status_code == 302
    case_id = hawk.cases()[0]["id"]
    draft_id = hawk.drafts(case_id)[0]["id"]

    page = client.get(f"/drafts/{draft_id}/preview").data.decode()
    assert "Bridge inspection reports" in page and "oro@slice.example" in page
    preview_hash = re.search(r'name="preview_hash" value="([0-9a-f]{64})"', page).group(1)
    r = post(client, f"/drafts/{draft_id}/send", {"preview_hash": preview_hash})  # missing confirmation
    assert not transport.sent
    r = post(client, f"/drafts/{draft_id}/send", {"preview_hash": preview_hash, "confirm": "1"})
    assert r.status_code == 302 and len(transport.sent) == 1
    body = client.get(f"/cases/{case_id}").data.decode()
    assert "Response clock not started" in body

    post(client, f"/cases/{case_id}/event", {"kind": "receipt", "event_date": "2026-11-23", "receipt_basis": "agency_ack"})
    body = client.get(f"/cases/{case_id}").data.decode()
    assert "2026-12-01" in body and "Why this date" in body and "Federal holiday: Thanksgiving Day" in body

    clock.value = date(2026, 12, 2)
    token = hawk.case(case_id)["token"]
    mid = hawk.one("SELECT message_id FROM filings WHERE case_id=?", (case_id,))["message_id"]
    eml = make_email("oro@slice.example", "requester@sample.example", f"Re: request [{token}]",
                     "Denied. Letter attached.", in_reply_to=mid,
                     attachments=[("letter.pdf", b"%PDF-1.4 denial", "application/pdf")])
    r = post(client, "/inbox/import", {"file": (io.BytesIO(eml), "reply.eml")}, content_type="multipart/form-data")
    assert r.status_code == 302
    msg = hawk.one("SELECT * FROM messages WHERE case_id=?", (case_id,))
    assert msg["status"] == "matched"
    assert b"Denied. Letter attached." in client.get(f"/messages/{msg['id']}").data
    post(client, f"/cases/{case_id}/event?message={msg['id']}",
         {"kind": "determination", "event_date": "2026-12-02", "outcome": "denied"})
    assert hawk.case(case_id)["status"] == "denied"
    assert hawk.active_deadline(case_id, "appeal")["due_on"] == "2026-12-23"

    post(client, f"/cases/{case_id}/drafts", {"kind": "appeal"})
    appeal = [d for d in hawk.drafts(case_id) if d["kind"] == "appeal"][0]
    assert client.get(f"/drafts/{appeal['id']}/handoff").status_code == 200
    r = post(client, f"/drafts/{appeal['id']}/handoff",
             {"submitted_on": "2026-12-02", "method": "portal", "file": (io.BytesIO(b"confirmation"), "conf.png")},
             content_type="multipart/form-data")
    assert r.status_code == 302 and hawk.case(case_id)["status"] == "appeal_filed"

    r = client.get(f"/cases/{case_id}/export")
    assert r.status_code == 200 and verify_bundle(r.data) == []
    post(client, f"/cases/{case_id}/close", {"reason": "denied_final"})
    assert hawk.case(case_id)["status"] == "closed"
    raw = client.get(f"/evidence/{msg['evidence_id']}/download")
    assert raw.headers["Content-Disposition"].startswith("attachment") and raw.data == eml


def test_demo_pages_render(client, hawk):
    assert post(client, "/demo/seed").status_code == 302
    pages = ["/", "/cases", "/inbox", "/agencies", "/jurisdictions", "/settings", "/cases/new?jurisdiction=us-nj",
             "/agencies/new?example=us-pa:1"]
    for c in hawk.cases():
        pages.append(f"/cases/{c['id']}")
        for kind in ("receipt", "extension", "determination", "no_response", "fee_estimate", "manual_due_date"):
            pages.append(f"/cases/{c['id']}/event?kind={kind}")
        for d in hawk.drafts(c["id"]):
            pages += [f"/drafts/{d['id']}", f"/drafts/{d['id']}/preview", f"/drafts/{d['id']}/handoff"]
    pages += [f"/messages/{m['id']}" for m in hawk.all("SELECT id FROM messages")]
    pages += [f"/evidence/{e['id']}" for e in hawk.all("SELECT id FROM evidence")]
    for url in pages:
        assert client.get(url).status_code == 200, url
    nj = [c for c in hawk.cases() if c["jurisdiction"] == "us-nj"][0]
    assert b"requires its official form" in client.get(f"/drafts/{hawk.drafts(nj['id'])[0]['id']}/preview").data
    assert hawk.one("SELECT COUNT(*) n FROM messages WHERE status='review'")["n"] == 1


def test_bundle_tamper_detected(hawk, new_case):
    case_id, _ = new_case()
    hawk.upload_evidence(case_id, "records.csv", b"a,b\n1,2\n", "text/csv", "records")
    name, blob = export_case(hawk, case_id)
    assert verify_bundle(blob) == []
    src, out = zipfile.ZipFile(io.BytesIO(blob)), io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for item in src.namelist():
            data = src.read(item)
            z.writestr(item, data.replace(b"1,2", b"9,9") if item.endswith("records.csv") else data)
    assert any("hash mismatch" in p for p in verify_bundle(out.getvalue()))
