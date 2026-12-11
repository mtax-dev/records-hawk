"""Repeatable offline sample: one synthetic PA case from draft to closed bundle, using an in-memory
transport and a controllable clock. No network. Run with `hawk sample`."""
from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

from .config import Config
from .export import export_case, verify_bundle
from .inbound import import_raw
from .mail import file_by_email, record_manual_filing
from .reminders import run_reminders
from .seed import make_email
from .service import Hawk


class MemoryTransport:
    """Test/sample transport. `script` items are raised in order before falling back to success."""
    name = "memory"

    def __init__(self, script=None):
        self.sent: list[tuple[bytes, str, list[str]]] = []
        self.script = list(script or [])

    def send(self, raw: bytes, mail_from: str, rcpt_to: list[str]) -> None:
        if self.script:
            action = self.script.pop(0)
            if isinstance(action, BaseException):
                raise action
        self.sent.append((raw, mail_from, rcpt_to))


class Clock:
    def __init__(self, today: date):
        self.value = today

    def __call__(self) -> date:
        return self.value


def run_journey(workdir: str | Path | None = None) -> dict:
    tmp = None
    if workdir is None:
        tmp = tempfile.TemporaryDirectory(prefix="records-hawk-sample-")
        workdir = tmp.name
    clock = Clock(date(2026, 11, 23))
    transport = MemoryTransport()
    cfg = Config.from_env(env={"RH_KNOWN_RECIPIENTS": "requester@sample.example"}, data_dir=workdir)
    hawk = Hawk(cfg, transport=transport, today=clock)
    steps: dict = {}

    agency = hawk.save_agency({
        "jurisdiction": "us-pa", "name": "Sample Borough (SYNTHETIC)", "role": "Agency Open Records Officer",
        "submission_method": "email", "submission_email": "oro@borough.example", "appeal_method": "manual",
        "appeal_url": "https://www.openrecords.pa.gov/Appeals/HowToFile.cfm",
        "source_url": "https://www.openrecords.pa.gov/RTKL/HowToFile.cfm", "verified_on": "2026-11-20",
        "attest": "1", "synthetic": "1"})
    case_id = hawk.create_case({
        "jurisdiction": "us-pa", "agency_id": str(agency), "title": "Snow plow GPS logs",
        "requester_name": "Sample Requester", "requester_email": "requester@sample.example",
        "description": "GPS location logs for borough snow plows during the storm of 2026-02-01.",
        "date_from": "2026-02-01", "date_to": "2026-02-03", "fee_cap": "20"})
    token = hawk.case(case_id)["token"]
    request = hawk.drafts(case_id)[0]["id"]
    steps["request_send"] = file_by_email(hawk, request, hawk.preview(request)["hash"], True, actor="sample")
    request_mid = hawk.one("SELECT message_id FROM filings WHERE draft_id=?", (request,))["message_id"]

    hawk.record_event(case_id, "receipt", {"event_date": "2026-11-23", "receipt_basis": "agency_ack"})
    steps["response_due"] = hawk.active_deadline(case_id, "response")["due_on"]  # 2026-12-01 (Thanksgiving skipped)

    clock.value = date(2026, 12, 2)
    first, second = run_reminders(hawk), run_reminders(hawk)
    steps["reminders_created"] = [first["created"], second["created"]]

    followup = hawk.create_draft(case_id, "followup")
    steps["followup_send"] = file_by_email(hawk, followup, hawk.preview(followup)["hash"], True)
    steps["followup_threads_request"] = request_mid.encode() in transport.sent[-1][0]

    reply = make_email("oro@borough.example", "requester@sample.example",
                       f"Re: Right-to-Know Law request: Snow plow GPS logs [{token}]",
                       "Your request is denied under section 708(b)(17). The response letter is attached.",
                       in_reply_to=request_mid, attachments=[("denial letter.pdf", b"%PDF-1.4 synthetic", "application/pdf")])
    steps["reply_import"] = import_raw(hawk, reply)["status"]
    steps["reply_reimport"] = import_raw(hawk, reply)["status"]
    msg = hawk.one("SELECT id, evidence_id FROM messages WHERE case_id=?", (case_id,))
    _, warnings = hawk.record_event(case_id, "determination", {"event_date": "2026-12-02", "outcome": "denied",
                                                               "summary": "Denied; letter mailed 2026-12-02"},
                                    message_row_id=msg["id"])
    steps["appeal_due"] = hawk.active_deadline(case_id, "appeal")["due_on"]  # 2026-12-23

    appeal = hawk.create_draft(case_id, "appeal")
    letter = hawk.one("SELECT id FROM evidence WHERE parent_id=?", (msg["evidence_id"],))["id"]
    d = hawk.draft(appeal)
    hawk.update_draft(appeal, {"to_addr": "", "subject": d["subject"], "body": d["body"],
                               "attachment_ids": [str(letter)]})
    clock.value = date(2026, 12, 4)
    record_manual_filing(hawk, appeal, {"submitted_on": "2026-12-04", "method": "portal",
                                        "confirmation": "OOR-SAMPLE-0001"}, None)
    steps["status_after_appeal"] = hawk.case(case_id)["status"]

    clock.value = date(2027, 1, 8)
    hawk.record_event(case_id, "appeal_decision", {"event_date": "2027-01-08", "summary": "OOR granted the appeal."})
    hawk.record_event(case_id, "records_received", {"event_date": "2027-01-08"},
                      upload=("gps-logs.csv", b"time,lat,lon\n", "text/csv", "records"))
    hawk.close_case(case_id, "appeal_resolved", "", acknowledge_open=False)
    name, blob = export_case(hawk, case_id)
    steps["bundle"] = name
    steps["bundle_problems"] = verify_bundle(blob)
    steps["final_status"] = hawk.case(case_id)["status"]
    steps["messages_sent"] = len(transport.sent)
    ok = (steps["request_send"] == "sent" and steps["response_due"] == "2026-12-01"
          and steps["reminders_created"][1] == 0 and steps["followup_threads_request"]
          and steps["reply_import"] == "matched" and steps["reply_reimport"] == "duplicate"
          and steps["appeal_due"] == "2026-12-23" and steps["final_status"] == "closed"
          and not steps["bundle_problems"])
    if tmp:
        hawk.db.close()
        tmp.cleanup()
    return {"ok": ok, "steps": steps}
