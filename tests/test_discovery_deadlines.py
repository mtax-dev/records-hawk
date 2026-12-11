"""v0.2: offline agency discovery, office calendars/receipt cutoffs, and iCalendar export."""
import json
import re
import sqlite3
from datetime import date, datetime
from html import unescape
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from records_hawk import deadlines as dl
from records_hawk import discovery
from records_hawk.calendar import BusinessCalendar
from records_hawk.db import init_db
from records_hawk.ics import build_ics
from records_hawk.mail import file_by_email
from records_hawk.packs import get_pack
from records_hawk.service import ValidationError
from records_hawk.web import create_app

NY = ZoneInfo("America/New_York")
OFFICE = {"time_zone": "America/New_York", "receipt_cutoff": "16:30", "cutoff_confirmed": "1",
          "office_source_url": "https://www.pa.gov/agencies/oa/contact-us/right-to-know-law",
          "office_verified_on": "2026-11-20"}


@pytest.fixture
def client(hawk):
    app = create_app(hawk)
    app.config["TESTING"] = True
    c = app.test_client()
    c.get("/")
    with c.session_transaction() as s:
        c.csrf = s["csrf"]
    return c


@pytest.fixture
def filed(hawk, new_case):
    def make(**agency):
        case_id, draft = new_case("us-pa", **agency)
        file_by_email(hawk, draft, hawk.preview(draft)["hash"], True)
        return case_id
    return make


def receipt(hawk, case_id, **extra):
    _, warnings = hawk.record_event(case_id, "receipt", {"event_date": "2026-11-23", "receipt_basis": "portal", **extra})
    return hawk.active_deadline(case_id, "response"), warnings


# ---- discovery -------------------------------------------------------------
def test_search_aliases_city_priority_and_jurisdiction_filter(hawk, new_case):
    top = discovery.search(hawk, "EPA")[0]
    assert top["origin"] == "starter" and top["example"] == "us-federal:0"
    assert discovery.search(hawk, "bethlehem", "us-pa")[0]["name"] == "City of Bethlehem"
    assert discovery.search(hawk, "bethlehem", "us-nj") == []
    assert discovery.search(hawk, "of the") == []                      # stopwords alone never match
    assert discovery.search(hawk, "environmental protection", "us-nj")[0]["name"].startswith("New Jersey")
    new_case("us-pa", name="Bethlehem Area School District")
    names = [r["name"] for r in discovery.search(hawk, "bethlehem", "us-pa")]
    assert names[0] == "City of Bethlehem" and "Bethlehem Area School District" in names


def test_foia_import_keeps_names_and_official_links_only(hawk):
    blob = json.dumps({"data": [
        {"attributes": {"title": "Federal Bureau of Investigation", "abbreviation": "FBI",
                        "website": {"uri": "https://www.fbi.gov/services/information-management/foipa"},
                        "email": "foia@example.gov", "submission_address": {"address_line1": "x"}}},
        {"attributes": {"title": "No website component"}}]}).encode()
    assert discovery.import_foia_metadata(hawk, blob) == 2
    assert "@" not in (hawk.cfg.data_dir / discovery.FOIA_IMPORT_FILE).read_text()
    hit = discovery.search(hawk, "fbi", "us-federal")[0]
    assert hit["origin"] == "foia_gov"
    pre = discovery.prefill(hawk, foia=str(hit["foia"]))
    assert "submission_method" not in pre and "verified_on" not in pre and "Not a filing route" in pre["notes"]
    assert discovery.search(hawk, "fbi", "us-pa") == []
    assert discovery.search(hawk, "no website")[0]["source_url"] == discovery.FOIA_LOOKUP
    with pytest.raises(ValidationError):
        discovery.import_foia_metadata(hawk, b"not json")


def test_foia_import_accepts_official_single_component_shape(hawk):
    blob = json.dumps({
        "data": {"id": "component-1", "attributes": {"title": "Sample Component", "abbreviation": None,
                                                     "website": {"uri": "http://legacy.example.gov"}},
                 "relationships": {"agency": {"data": {"id": "department-1"}}}},
        "included": [{"id": "department-1", "type": "agency",
                      "attributes": {"name": "Demo Department", "abbreviation": "DD"}}],
    }).encode()
    assert discovery.import_foia_metadata(hawk, blob) == 1
    hit = discovery.search(hawk, "Sample Component Demo Department")[0]
    assert hit["name"] == "Sample Component (Demo Department)"
    assert hit["source_url"] == discovery.FOIA_LOOKUP


def test_discovery_pages(client):
    page = client.get("/agencies?q=OA&jurisdiction=us-pa").get_data(as_text=True)
    assert "Pennsylvania Office of Administration" in page and "AOROSearch.cfm" in page
    page = client.get("/cases/new?jurisdiction=us-nj&q=wildwood").get_data(as_text=True)
    routes = [parse_qs(urlsplit(unescape(link)).query) for link in re.findall(r'href="([^"]+)"', page)]
    matched = next(route for route in routes if route.get("example") == ["us-nj:0"])
    assert matched["next"] == ["/cases/new?jurisdiction=us-nj"] and "www.nj.gov/opra/" in page
    form = client.get("/agencies/new?example=us-pa:0").get_data(as_text=True)
    assert "check the live instructions" in form
    assert 'name="verified_on" type="date" value=""' in form and 'id="attest" name="attest" type="checkbox" value="1" ' in form


# ---- deadlines -------------------------------------------------------------
def test_existing_db_migrates_additively(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE agencies (id INTEGER PRIMARY KEY, jurisdiction TEXT NOT NULL, name TEXT NOT NULL)")
    conn.execute("INSERT INTO agencies (jurisdiction, name) VALUES ('us-pa', 'Old route')")
    init_db(conn)
    init_db(conn)  # idempotent
    row = conn.execute("SELECT time_zone, receipt_cutoff, cutoff_confirmed FROM agencies").fetchone()
    assert row == ("", "", 0)


def test_date_only_receipt_unchanged_for_existing_routes(hawk, filed):
    d, warnings = receipt(hawk, filed(), receipt_time="18:00")
    assert d["due_on"] == "2026-12-01"
    assert "receipt_adjustment" not in d["basis"] and "office_calendar" not in d["basis"]
    assert any("date-only rule applies" in w for w in warnings)


def test_confirmed_cutoff_moves_after_hours_receipt(hawk, filed):
    case_id = filed(**OFFICE)
    d, _ = receipt(hawk, case_id, receipt_time="2026-11-23T22:45:00Z")  # 17:45 in New York
    assert d["due_on"] == "2026-12-02"
    ra = d["basis"]["receipt_adjustment"]
    assert ra["applied"] and ra["observed_date"] == "2026-11-23" and ra["effective_date"] == "2026-11-24"
    assert d["basis"]["observed_receipt"] == "2026-11-23" and d["basis"]["effective_receipt"] == "2026-11-24"
    ev = hawk.one("SELECT event_date, data FROM events WHERE kind='receipt'")
    assert ev["event_date"] == "2026-11-23" and json.loads(ev["data"])["effective_receipt_date"] == "2026-11-24"


def test_cutoff_requirements(hawk, filed):
    case_id = filed(**OFFICE)
    d, _ = receipt(hawk, case_id, receipt_time="16:30")              # at the cutoff: same day
    assert d["due_on"] == "2026-12-01" and not d["basis"]["receipt_adjustment"]["applied"]
    d, _ = receipt(hawk, case_id)                                      # no time recorded: date-only
    assert d["due_on"] == "2026-12-01" and "receipt_adjustment" not in d["basis"]
    with pytest.raises(ValidationError) as exc:
        receipt(hawk, case_id, receipt_time="18:00", receipt_basis="agency_ack")
    assert "receipt_time" in exc.value.errors
    with pytest.raises(ValidationError):
        receipt(hawk, case_id, receipt_time="2026-11-23T03:00:00Z")     # Nov 22 in New York
    unconfirmed = filed(**(OFFICE | {"cutoff_confirmed": ""}))
    assert receipt(hawk, unconfirmed, receipt_time="18:00")[0]["due_on"] == "2026-12-01"
    with pytest.raises(ValidationError) as exc:
        hawk.save_agency({**OFFICE, "time_zone": "Mars/Base", "office_source_url": ""})
    assert {"time_zone", "office_source_url"} <= exc.value.errors.keys()


def test_effective_receipt_skips_local_closures_and_weekends():
    office = {"receipt_cutoff": "16:30", "cutoff_confirmed": 1, "time_zone": "America/New_York"}
    cal = BusinessCalendar(office={date(2026, 11, 24): (False, "Borough closure", "https://example.gov/hours")})
    eff, info = dl.effective_receipt(cal, date(2026, 11, 23), datetime(2026, 11, 23, 17, 0, tzinfo=NY), office)
    assert eff == date(2026, 11, 25) and info["skipped"] == [("2026-11-24", "Agency closure: Borough closure")]
    eff, info = dl.effective_receipt(cal, date(2026, 11, 21), datetime(2026, 11, 21, 9, 0, tzinfo=NY), office)
    assert eff == date(2026, 11, 23) and "closed day" in info["rule"]       # Saturday, even in the morning
    open_sat = BusinessCalendar(office={date(2026, 11, 21): (True, "Saturday hours", "https://example.gov/hours")})
    assert open_sat.closed_reason(date(2026, 11, 21)) is None


def test_office_closure_drives_response_not_appeal(hawk, filed, clock):
    case_id = filed(**OFFICE)
    agency_id = hawk.case(case_id)["agency_id"]
    hawk.add_agency_day(agency_id, {"day": "2026-11-27", "is_open": "0", "note": "County holiday",
                                    "source_url": "https://www.bethlehem-pa.gov/meet-your-government/right-to-know-law/"})
    d, _ = receipt(hawk, case_id)
    assert d["due_on"] == "2026-12-02"
    assert d["basis"]["office_calendar"]["overrides"][0][:3] == ["2026-11-27", "closed", "County holiday"]
    hawk.record_event(case_id, "determination", {"event_date": "2026-11-23", "outcome": "denied"})
    appeal = hawk.active_deadline(case_id, "appeal")
    expected, _ = dl.appeal_deadline(get_pack("us-pa"), BusinessCalendar(), date(2026, 11, 23), "t")
    assert appeal["due_on"] == expected.isoformat()
    assert "Agency closure" not in json.dumps(appeal["basis"])


def test_settings_changes_do_not_rewrite_history(hawk, filed):
    case_id = filed(**OFFICE)
    d, _ = receipt(hawk, case_id)
    hawk.add_agency_day(hawk.case(case_id)["agency_id"], {"day": "2026-11-24", "is_open": "0", "note": "Closed",
                                                          "source_url": "https://example.gov/hours"})
    hawk.add_closure("2026-11-25", "us-pa", "State closure")
    assert hawk.active_deadline(case_id, "response") == d


# ---- iCalendar -------------------------------------------------------------
def test_ics_structure_privacy_and_stable_uid(hawk, filed, client):
    case_id = filed()
    receipt(hawk, case_id)
    token = hawk.case(case_id)["token"]
    first = build_ics(hawk, case_id)
    hawk.record_event(case_id, "extension", {"event_date": "2026-11-23", "new_due_date": "2026-12-15",
                                             "summary": "Agency extension notice", "upload_kind": "agency_letter"},
                      upload=("notice.txt", b"extension", "text/plain", "agency_letter"))
    second = build_ics(hawk, case_id)
    uid = f"UID:{token.lower()}-response@records-hawk.local"
    assert uid in first and uid in second
    assert "SEQUENCE:0" in first and "SEQUENCE:1" in second
    assert "DTSTART;VALUE=DATE:20261201" in first and "DTSTART;VALUE=DATE:20261215" in second
    assert "DTEND;VALUE=DATE:20261216" in second and "TRIGGER:-P3D" in second
    lines = second.split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-2] == "END:VCALENDAR" and lines[-1] == ""
    assert "\n" not in second.replace("\r\n", "")
    assert all(len(x.encode()) <= 75 for x in lines)
    for tag in ("VCALENDAR", "VEVENT", "VALARM"):
        assert second.count(f"BEGIN:{tag}") == second.count(f"END:{tag}") >= 1
    assert all(k in second for k in ("VERSION:2.0", "PRODID:", "DTSTAMP:"))
    unfolded = second.replace("\r\n ", "")
    for private in ("Sample Requester", "requester@sample.example", "Test request", "final reports"):
        assert private not in unfolded
    resp = client.get("/deadlines.ics")
    assert resp.mimetype == "text/calendar" and uid in resp.get_data(as_text=True).replace("\r\n ", "")
    assert client.get(f"/cases/{case_id}/deadlines.ics").status_code == 200
