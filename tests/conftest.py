import socket
from datetime import date

import pytest

from records_hawk.config import Config
from records_hawk.journey import Clock, MemoryTransport
from records_hawk.service import Hawk

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any non-loopback connection attempt fails the test: no agency or mail traffic, ever."""
    real_connect = socket.socket.connect

    def guarded(self, address):
        if isinstance(address, tuple) and address[0] not in LOOPBACK:
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def clock():
    return Clock(date(2026, 11, 23))


@pytest.fixture
def transport():
    return MemoryTransport()


@pytest.fixture
def hawk(tmp_path, clock, transport):
    cfg = Config.from_env(env={"RH_KNOWN_RECIPIENTS": "requester@sample.example"}, data_dir=tmp_path)
    return Hawk(cfg, transport=transport, today=clock)


AGENCY = {"name": "Test Agency (SYNTHETIC)", "submission_method": "email", "submission_email": "records@agency.example",
          "appeal_method": "manual", "source_url": "https://example.org/official", "verified_on": "2026-11-01",
          "attest": "1", "synthetic": "1"}


@pytest.fixture
def new_case(hawk):
    def make(jurisdiction="us-pa", **agency_overrides):
        agency = hawk.save_agency(AGENCY | {"jurisdiction": jurisdiction} | agency_overrides)
        case_id = hawk.create_case({
            "jurisdiction": jurisdiction, "agency_id": str(agency), "title": "Test request",
            "requester_name": "Sample Requester", "requester_email": "requester@sample.example",
            "description": "All final reports about the sample program for the stated period.",
            "date_from": "2026-01-01", "date_to": "2026-03-31", "fee_cap": "15"})
        return case_id, hawk.drafts(case_id)[0]["id"]
    return make
