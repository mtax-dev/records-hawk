"""Operator-tagged released records, with pointers to byte-exact case evidence."""

import json

from .service import Hawk, ValidationError


RECORD_TYPES = {
    "bid_tabulation": "Bid tabulation",
    "award_notice": "Award notice",
    "executed_contract": "Executed contract",
    "purchase_order": "Purchase order",
    "invoice": "Invoice",
    "other": "Other released record",
}


def tag_record(hawk: Hawk, evidence_id: int, kind: str, locator: str) -> int:
    item = hawk.one("SELECT * FROM evidence WHERE id=?", (evidence_id,))
    if not item or not item["case_id"] or item["kind"] not in ("records", "attachment", "other"):
        raise ValidationError({"file": "Select a released document attached to a case."})
    if kind not in RECORD_TYPES:
        raise ValidationError({"kind": "Choose a released record type."})
    locator = locator.strip()
    if len(locator) > 300:
        raise ValidationError({"locator": "Keep the page, tab or row reference under 300 characters."})
    previous = hawk.one("SELECT data FROM events WHERE evidence_id=? AND kind='record_tagged' ORDER BY id DESC LIMIT 1",
                        (evidence_id,))
    label = {"record_type": kind, "locator": locator}
    if not previous or json.loads(previous["data"]) != label:
        hawk._event(item["case_id"], "record_tagged", hawk.today(), RECORD_TYPES[kind], label, evidence_id)
        hawk.db.commit()
    return item["case_id"]


def records_index(hawk: Hawk, case_id: int) -> dict:
    case = hawk.case(case_id)
    if not case:
        raise KeyError(case_id)
    agency = hawk.agency(case["agency_id"])
    annotations = {
        row["evidence_id"]: json.loads(row["data"])
        for row in hawk.all("SELECT evidence_id, data FROM events WHERE case_id=? AND kind='record_tagged' ORDER BY id",
                            (case_id,))
    }
    return {
        "format": "records-hawk-released-records/1",
        "case": case["token"],
        "jurisdiction": case["jurisdiction"],
        "agency": {"name": agency["name"], "source_url": agency["source_url"]},
        "records": [
            {
                "evidence_id": item["id"],
                "path": f"evidence/{item['id']:05d}-{item['filename']}",
                "filename": item["filename"],
                "sha256": item["sha256"],
                "size": item["size"],
                "content_type": item["content_type"],
                "source": item["source"],
                "stored_at": item["created_at"],
                **annotations.get(item["id"], {"record_type": None, "locator": ""}),
            }
            for item in hawk.case_evidence(case_id)
            if item["kind"] == "records" or item["id"] in annotations
        ],
    }
