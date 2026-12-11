"""Golden date tables for the jurisdiction packs and calendar edges."""
from datetime import date

import pytest

from records_hawk import deadlines as dl
from records_hawk.calendar import BusinessCalendar, federal_holidays
from records_hawk.packs import all_packs, get_pack, validate_pack

CAL = BusinessCalendar()


def test_federal_holidays_observed_shifts():
    h2026 = federal_holidays(2026)
    assert date(2026, 7, 3) in h2026            # July 4 2026 is a Saturday
    assert date(2026, 11, 26) in h2026          # Thanksgiving
    assert date(2026, 6, 19) in h2026           # Juneteenth
    assert "New Year" in CAL.closed_reason(date(2027, 12, 31))  # Jan 1 2028 is a Saturday


@pytest.mark.parametrize("pack,receipt,due", [
    ("us-federal", date(2026, 12, 18), date(2027, 1, 20)),  # skips Dec 25, Jan 1, MLK Jan 18
    ("us-pa", date(2026, 11, 23), date(2026, 12, 1)),       # skips Thanksgiving + weekend
    ("us-nj", date(2026, 12, 11), date(2026, 12, 22)),      # 7 business days, weekend skipped
])
def test_response_deadlines(pack, receipt, due):
    got, basis = dl.response_deadline(get_pack(pack), CAL, receipt, "test")
    assert got == due
    assert basis["pack_version"] == get_pack(pack)["version"]
    assert basis["citation"] and basis["limitations"]


def test_configured_closure_moves_deadline():
    cal = BusinessCalendar({date(2026, 11, 27): "State holiday: day after Thanksgiving"})
    got, basis = dl.response_deadline(get_pack("us-pa"), cal, date(2026, 11, 23), "test")
    assert got == date(2026, 12, 2)
    assert ["2026-11-27", "Configured closure: State holiday: day after Thanksgiving"] in [list(s) for s in basis["skipped"]]


def test_pa_appeal_15_business_days():
    got, _ = dl.appeal_deadline(get_pack("us-pa"), CAL, date(2026, 12, 2), "test")
    assert got == date(2026, 12, 23)


def test_nj_appeal_rolls_closed_last_day_forward():
    got, basis = dl.appeal_deadline(get_pack("us-nj"), CAL, date(2026, 10, 28), "test")
    assert got == date(2026, 12, 14)  # day 45 is Saturday Dec 12
    assert [s[0] for s in basis["skipped"]] == ["2026-12-12", "2026-12-13"]


def test_federal_appeal_comes_only_from_letter():
    pack = get_pack("us-federal")
    due, basis = dl.appeal_deadline(pack, CAL, date(2026, 12, 1), "test")
    assert due is None and basis["warnings"]
    due, basis = dl.appeal_deadline(pack, CAL, date(2026, 12, 1), "test", stated=date(2027, 3, 1))
    assert due == date(2027, 3, 1) and not basis["warnings"]
    _, basis = dl.appeal_deadline(pack, CAL, date(2026, 12, 1), "test", stated=date(2027, 1, 15))
    assert basis["warnings"]


def test_packs_valid_and_link_only_examples():
    packs = all_packs()
    assert set(packs) == {"us-federal", "us-pa", "us-nj"}
    for pack in packs.values():
        assert validate_pack(pack) == []
        assert all(s["url"].startswith("https://") for s in pack["sources"])
        for ex in pack["example_agencies"]:
            assert "@" not in str(ex), "examples must be official links only, never copied contacts"
