"""Offline synthetic journey (also runnable as `hawk sample`) plus reminder dedupe and closure guard."""
from datetime import date

import pytest

from records_hawk.journey import run_journey
from records_hawk.mail import file_by_email
from records_hawk.reminders import run_reminders
from records_hawk.service import ValidationError


def test_offline_journey(tmp_path):
    result = run_journey(tmp_path)
    assert result["ok"], result["steps"]
    assert result["steps"]["messages_sent"] == 2  # request + follow-up; the appeal was a manual handoff


def test_no_receipt_reminder_and_closure_guard(hawk, clock, new_case):
    case_id, draft = new_case()
    file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)
    clock.value = date(2026, 12, 1)  # 8 days later; PA follow-up interval is 7
    assert run_reminders(hawk)["created"] == 1
    assert run_reminders(hawk)["created"] == 0
    hawk.record_event(case_id, "receipt", {"event_date": "2026-12-01", "receipt_basis": "agency_ack"})
    assert run_reminders(hawk)["open"] == 0  # superseded reminder resolved
    with pytest.raises(ValidationError) as exc:
        hawk.close_case(case_id, "withdrawn", "", acknowledge_open=False)
    assert "acknowledge_open" in exc.value.errors
    hawk.close_case(case_id, "withdrawn", "", acknowledge_open=True)
    with pytest.raises(ValidationError):
        hawk.record_event(case_id, "receipt", {"event_date": "2026-12-01", "receipt_basis": "agency_ack"})


def test_receipt_requires_filing_and_no_future_dates(hawk, new_case):
    case_id, _ = new_case()
    with pytest.raises(ValidationError) as exc:
        hawk.record_event(case_id, "receipt", {"event_date": "2026-11-23", "receipt_basis": "agency_ack"})
    assert "kind" in exc.value.errors
    with pytest.raises(ValidationError) as exc:
        hawk.record_event(case_id, "note", {"event_date": "2030-01-01", "summary": "x"})
    assert "event_date" in exc.value.errors


def test_extension_needs_evidence_and_preserves_history(hawk, clock, new_case):
    case_id, draft = new_case()
    file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)
    hawk.record_event(case_id, "receipt", {"event_date": "2026-11-23", "receipt_basis": "agency_ack"})
    clock.value = date(2026, 11, 30)
    with pytest.raises(ValidationError):
        hawk.record_event(case_id, "extension", {"event_date": "2026-11-30", "new_due_date": "2027-01-15"})
    _, warnings = hawk.record_event(case_id, "extension", {"event_date": "2026-11-30", "new_due_date": "2027-01-15"},
                                    upload=("notice.txt", b"30-day extension", "text/plain", "agency_letter"))
    assert any("30 calendar days" in w for w in warnings)  # 2027-01-15 is > 30 days after 2026-12-01
    all_dl = hawk.deadlines(case_id, active_only=False)
    assert [d["due_on"] for d in all_dl] == ["2026-12-01", "2027-01-15"]
    assert all_dl[0]["active"] == 0 and all_dl[0]["basis"]["rule"]  # original calculation kept
    assert hawk.case(case_id)["status"] == "extended"
