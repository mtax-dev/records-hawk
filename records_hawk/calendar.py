"""Business-day calendar: weekends, US federal holidays (5 U.S.C. 6103 as listed by OPM) and
operator-configured closures. State holidays and ad-hoc agency closures are NOT built in; operators
add them as closures. Inauguration Day (DC area only) is not included."""
from __future__ import annotations

from datetime import date, timedelta


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def federal_holidays(year: int) -> dict[date, str]:
    """Observed federal holidays whose *actual* date falls in `year`."""
    fixed = [
        (date(year, 1, 1), "New Year's Day"),
        (date(year, 7, 4), "Independence Day"),
        (date(year, 11, 11), "Veterans Day"),
        (date(year, 12, 25), "Christmas Day"),
    ]
    if year >= 2021:
        fixed.append((date(year, 6, 19), "Juneteenth National Independence Day"))
    out = {_observed(d): name for d, name in fixed}
    out[_nth_weekday(year, 1, 0, 3)] = "Birthday of Martin Luther King, Jr."
    out[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    out[_last_weekday(year, 5, 0)] = "Memorial Day"
    out[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    out[_nth_weekday(year, 10, 0, 2)] = "Columbus Day"
    out[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    return out


class BusinessCalendar:
    def __init__(self, closures: dict[date, str] | None = None, federal: bool = True,
                 office: dict[date, tuple] | None = None):
        """`office` holds source-backed per-agency overrides {day: (is_open, note, source_url)}; they win over weekends,
        federal holidays and jurisdiction-wide closures."""
        self.closures = closures or {}
        self.federal = federal
        self.office = office or {}
        self._cache: dict[int, dict[date, str]] = {}

    def _holidays(self, year: int) -> dict[date, str]:
        if year not in self._cache:
            # Jan 1 on a Saturday is observed on Dec 31 of the prior year.
            merged = federal_holidays(year)
            merged.update({d: n for d, n in federal_holidays(year + 1).items() if d.year == year})
            self._cache[year] = {d: n for d, n in merged.items() if d.year == year}
        return self._cache[year]

    def closed_reason(self, d: date) -> str | None:
        if d in self.office:
            is_open, note = self.office[d][:2]
            return None if is_open else f"Agency closure: {note}"
        if d.weekday() == 5:
            return "Saturday"
        if d.weekday() == 6:
            return "Sunday"
        if self.federal and d in self._holidays(d.year):
            return f"Federal holiday: {self._holidays(d.year)[d]}"
        if d in self.closures:
            return f"Configured closure: {self.closures[d]}"
        return None

    def add_business_days(self, start: date, n: int) -> tuple[date, list[tuple[str, str]]]:
        """Count n business days after `start` (the start day itself is not counted)."""
        skipped: list[tuple[str, str]] = []
        d, counted = start, 0
        while counted < n:
            d += timedelta(days=1)
            reason = self.closed_reason(d)
            if reason:
                skipped.append((d.isoformat(), reason))
            else:
                counted += 1
        return d, skipped

    def next_business_day(self, d: date) -> tuple[date, list[tuple[str, str]]]:
        """First business day strictly after d, with the closed days passed over."""
        return self.add_business_days(d, 1)

    def roll_forward(self, d: date) -> tuple[date, list[tuple[str, str]]]:
        skipped: list[tuple[str, str]] = []
        while (reason := self.closed_reason(d)):
            skipped.append((d.isoformat(), reason))
            d += timedelta(days=1)
        return d, skipped

    def business_days_between(self, start: date, end: date) -> int:
        """Business days after start up to and including end (0 if end <= start)."""
        n, d = 0, start
        while d < end:
            d += timedelta(days=1)
            if not self.closed_reason(d):
                n += 1
        return n
