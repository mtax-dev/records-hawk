"""Deadline estimates with an explicit reason trail. Pure functions; no I/O.

Every result carries the rule, citation, trigger, skipped days, pack version and limitations so the
UI can show *why* a date was produced. These are estimates, not legal advice."""
from __future__ import annotations

from datetime import date, timedelta

from .calendar import BusinessCalendar

DISCLAIMER = "Estimate, not legal advice. Confirm against the statute, agency notices and the appeal body."


def _basis(pack: dict, **kw) -> dict:
    base = {
        "pack": pack["code"],
        "pack_version": pack["version"],
        "calendar_note": pack["calendar_note"],
        "disclaimer": DISCLAIMER,
        "skipped": [],
        "warnings": [],
    }
    base.update(kw)
    return base


def response_deadline(pack: dict, cal: BusinessCalendar, receipt: date, trigger: str) -> tuple[date, dict]:
    rule = pack["response"]
    due, skipped = cal.add_business_days(receipt, rule["days"])
    return due, _basis(
        pack, rule=rule["label"], citation=rule["citation"], trigger=trigger,
        start_date=receipt.isoformat(), days=rule["days"], unit="business days", skipped=skipped,
        limitations=pack["limitations"],
    )


def appeal_deadline(pack: dict, cal: BusinessCalendar, notice: date, trigger: str,
                    stated: date | None = None) -> tuple[date | None, dict]:
    rule = pack["appeal"]
    common = dict(citation=rule["citation"], trigger=trigger, start_date=notice.isoformat(),
                  limitations=[rule["note"]], appeal_body=rule["body"], appeal_url=rule["url"])
    mode = rule["mode"]
    if mode == "stated":
        if stated is None:
            return None, _basis(pack, rule="Appeal deadline must be taken from the determination letter",
                                warnings=["No stated appeal deadline entered; no date computed."], **common)
        warnings = []
        if stated < notice + timedelta(days=rule["min_calendar_days"]):
            warnings.append(f"Stated date is less than {rule['min_calendar_days']} calendar days after the notice; "
                            "check the letter and agency regulations.")
        return stated, _basis(pack, rule="Appeal deadline as stated in the agency's determination letter",
                              days=None, unit="as stated", warnings=warnings, **common)
    if mode == "business":
        due, skipped = cal.add_business_days(notice, rule["days"])
        return due, _basis(pack, rule=f"Appeal within {rule['days']} business days of the {rule['start']}",
                           days=rule["days"], unit="business days", skipped=skipped, **common)
    # calendar_roll
    raw = notice + timedelta(days=rule["days"])
    due, skipped = cal.roll_forward(raw)
    return due, _basis(pack, rule=f"Appeal within {rule['days']} calendar days of the {rule['start']}; "
                                  "a closed last day moves to the next business day",
                       days=rule["days"], unit="calendar days", skipped=skipped, **common)


def manual_basis(pack: dict, kind: str, reason: str, trigger: str, source: str) -> dict:
    return _basis(pack, rule=f"{kind.title()} date entered by operator ({source.replace('_', ' ')})",
                  citation=pack["extension"]["citation"] if kind == "response" else pack["appeal"]["citation"],
                  trigger=trigger, reason=reason, limitations=[pack["extension"]["note"]]
                  if kind == "response" else [pack["appeal"]["note"]])
