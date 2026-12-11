"""Synthetic demo data. Every agency and address here is fictional (.example domains); real agency contacts
are never seeded. The demo always uses the sandbox transport, even if live SMTP is configured."""
from __future__ import annotations

from datetime import timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from datetime import datetime, timezone

from .inbound import import_raw
from .mail import SandboxTransport, file_by_email, record_manual_filing
from .service import Hawk, ValidationError

REQUESTER = {"requester_name": "Jordan Example", "requester_email": "jordan@requester.example",
             "requester_address": "100 Sample Street, Exampletown", "requester_phone": ""}


def make_email(from_addr: str, to_addr: str, subject: str, body: str, in_reply_to: str = "",
               attachments: list[tuple[str, bytes, str]] = (), message_id: str | None = None, **headers) -> bytes:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"], msg["Subject"] = from_addr, to_addr, subject
    msg["Date"] = format_datetime(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc))
    msg["Message-ID"] = message_id or make_msgid(domain="agency.example")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    for k, v in headers.items():
        msg[k.replace("_", "-")] = v
    msg.set_content(body)
    for name, data, ctype in attachments:
        main, _, sub = ctype.partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return msg.as_bytes()


def _agency(hawk: Hawk, **kw) -> int:
    base = {"synthetic": "1", "attest": "1", "verified_on": hawk.today().isoformat(), "appeal_method": "manual"}
    return hawk.save_agency(base | kw)


def seed_demo(hawk: Hawk) -> dict:
    if not hawk.is_empty():
        raise ValidationError({"demo": "Demo data can only be loaded into an empty instance."})
    saved, hawk._transport = hawk._transport, SandboxTransport(hawk.cfg.outbox_dir)
    today = hawk.today()
    try:
        fed = _agency(hawk, jurisdiction="us-federal", name="Example Federal Bureau (SYNTHETIC)",
                      role="Component FOIA office", submission_method="portal",
                      portal_url="https://portal.bureau.example/foia", appeal_method="portal",
                      appeal_url="https://portal.bureau.example/foia/appeal",
                      source_url="https://www.foia.gov/agency-search.html",
                      notes="Synthetic demo route. Real routes come from FOIA.gov agency search or the agency site.")
        pa = _agency(hawk, jurisdiction="us-pa", name="Example Township (SYNTHETIC)", role="Agency Open Records Officer",
                     submission_method="email", submission_email="rtk@township.example",
                     form_url="https://www.openrecords.pa.gov/RTKL/Forms.cfm", appeal_method="portal",
                     appeal_url="https://www.openrecords.pa.gov/Appeals/HowToFile.cfm",
                     appeal_notes="Executive local agency: appeal to the Office of Open Records.",
                     source_url="https://www.openrecords.pa.gov/RTKL/HowToFile.cfm")
        nj = _agency(hawk, jurisdiction="us-nj", name="Example Borough Clerk (SYNTHETIC)", role="Agency records custodian",
                     submission_method="email", submission_email="opra@borough.example", form_required="1",
                     form_url="https://www.nj.gov/grc/public/request/", appeal_method="portal",
                     appeal_url="https://nj.gov/grc/register/", source_url="https://www.nj.gov/grc/public/request/")

        # 1. PA: emailed (sandbox), receipt recorded, agency replied in-thread asking for an extension.
        c1 = hawk.create_case(REQUESTER | {
            "jurisdiction": "us-pa", "agency_id": str(pa), "title": "Road salt purchase contracts",
            "description": "Contracts, purchase orders and invoices for road salt purchased by the township.",
            "date_from": "2025-01-01", "date_to": "2025-12-31", "fee_cap": "25"})
        d1 = hawk.drafts(c1)[0]["id"]
        file_by_email(hawk, d1, hawk.preview(d1)["hash"], True, actor="demo")
        hawk.record_event(c1, "receipt", {"event_date": today.isoformat(), "receipt_basis": "operator",
                                          "summary": "Demo: email delivered to the township's RTK address."},
                          actor="demo")
        mid = hawk.one("SELECT message_id FROM filings WHERE case_id=?", (c1,))["message_id"]
        token = hawk.case(c1)["token"]
        import_raw(hawk, make_email("rtk@township.example", REQUESTER["requester_email"],
                                    f"Re: Right-to-Know Law request: Road salt purchase contracts [{token}]",
                                    "We received your request. We need additional time to retrieve records from "
                                    "storage and will respond within 30 days.\n\nOpen Records Officer",
                                    in_reply_to=mid), source="demo", actor="demo")

        # 2. NJ: draft only; the agency route requires its official form (shows the form workflow blocker).
        hawk.create_case(REQUESTER | {
            "jurisdiction": "us-nj", "agency_id": str(nj), "title": "Council meeting minutes",
            "description": "Approved minutes of all borough council meetings, including executive session minutes "
                           "released to date.", "date_from": "2026-01-01", "date_to": "2026-06-30"})

        # 3. Federal: filed by portal handoff, received, denied; appeal draft started.
        c3 = hawk.create_case(REQUESTER | {
            "jurisdiction": "us-federal", "agency_id": str(fed), "title": "Inspection reports for Example Plant",
            "description": "Final inspection reports and correspondence about inspections of the Example Plant "
                           "facility.", "date_from": "2024-01-01", "date_to": "2025-12-31", "fee_cap": "50"})
        d3 = hawk.drafts(c3)[0]["id"]
        record_manual_filing(hawk, d3, {"submitted_on": (today - timedelta(days=40)).isoformat(), "method": "portal",
                                        "confirmation": "DEMO-2026-000123"}, None, actor="demo")
        hawk.record_event(c3, "receipt", {"event_date": (today - timedelta(days=39)).isoformat(),
                                          "receipt_basis": "portal", "summary": "Portal shows received."}, actor="demo")
        letter = ("DEMO determination letter (synthetic).\nYour request is denied under Exemption 7(A).\n"
                  f"You may appeal within 90 days of the date of this letter.\n").encode()
        hawk.record_event(c3, "determination", {
            "event_date": (today - timedelta(days=2)).isoformat(), "outcome": "denied",
            "stated_appeal_date": (today - timedelta(days=2) + timedelta(days=90)).isoformat(),
            "summary": "Denied in full; appeal window stated in the letter."},
            upload=("determination-letter.txt", letter, "text/plain", "agency_letter"), actor="demo")
        hawk.create_draft(c3, "appeal")

        # 4. A message nobody can thread: lands in the review queue.
        import_raw(hawk, make_email("clerk@unknown-agency.example", REQUESTER["requester_email"],
                                    "Your records request", "Please call our office about your request."),
                   source="demo", actor="demo")
    finally:
        hawk._transport = saved
    return {"agencies": 3, "cases": 3}
