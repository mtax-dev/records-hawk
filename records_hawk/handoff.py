"""Portable details for operator-led portal or mail submission."""

from .packs import get_pack
from .service import Hawk


def handoff_data(hawk: Hawk, draft_id: int) -> dict:
    draft = hawk.preview(draft_id)
    case, agency = draft["case"], draft["agency"]
    pack = get_pack(case["jurisdiction"])
    kind = draft["draft"]["kind"]
    is_appeal = kind == "appeal"
    appeal_instructions = agency["appeal_url"] or pack["appeal"]["url"]
    return {
        "format": "records-hawk-handoff/1",
        "case": case["token"],
        "jurisdiction": case["jurisdiction"],
        "kind": kind,
        "agency": agency["name"],
        "route": {
            "method": agency["appeal_method"] if is_appeal else agency["submission_method"],
            "email": draft["to"],
            "portal_url": (agency["appeal_url"] if agency["appeal_method"] == "portal" else "")
                          if is_appeal else agency["portal_url"],
            "mailing_address": "" if is_appeal else agency["mailing_address"],
            "instructions_url": appeal_instructions if is_appeal else agency["source_url"],
            "form_url": "" if is_appeal else agency["form_url"] or pack["form"]["url"],
            "verified_on": agency["verified_on"],
        },
        "draft": {"subject": draft["subject"], "text": draft["body"], "fingerprint": draft["hash"]},
        "attachments": [
            {field: item[field] for field in ("id", "filename", "sha256", "size", "content_type")}
            for item in draft["attachments"]
        ],
    }
