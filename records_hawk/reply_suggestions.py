"""Turn explicit phrases in current message text into editable review suggestions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class Suggestion:
    kind: str
    field: str
    value: str
    excerpt: str


MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
MONTH_NUMBERS = {
    name.lower(): index
    for index, month in enumerate(MONTHS, 1)
    for name in (month, month[:3])
}
MONTH_NUMBERS["sept"] = 9
MONTH_PATTERN = "|".join(sorted(MONTH_NUMBERS, key=len, reverse=True))
DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|(?:{MONTH_PATTERN})\.?\s+\d{{1,2}},?\s+\d{{4}})"
QUOTE_MARKER = re.compile(r"^\s*(?:[-_]{2,}\s*(?:original|forwarded) message|on .{1,250} wrote:)", re.I)
TRACKING = re.compile(
    r"\b(?:(?:tracking|request|reference|case)\s+(?:number|no\.?|id)|tracking\s*#)\s*"
    r"[:#]?\s*(?:is\s+)?([A-Z0-9][A-Z0-9-]{2,47})(?![\w-])",
    re.I,
)
RECEIPT = re.compile(
    rf"\b(?:received\b[^.!?]{{0,45}}?\b(?:request|submission)\s+on|"
    rf"(?:request|submission)\b[^.!?]{{0,50}}?\breceived\s+on)\s+({DATE})\b",
    re.I,
)
EXTENSION = re.compile(rf"\b(?:until|through|by|due date\s+(?:is|of))\s+({DATE})\b", re.I)
FEE = re.compile(
    r"\b(?:estimated (?:fee|cost)s?|fee estimate)\b[^.!?]{0,35}?\$\s*"
    r"((?:\d{1,3}(?:,\d{3})+|\d{1,9})(?:\.\d{1,2})?)(?![\d,]|\.\d)",
    re.I,
)


def _date_value(text: str) -> str | None:
    try:
        if text[0].isdigit():
            return date.fromisoformat(text).isoformat()
        month, day, year = text.lower().replace(".", "").replace(",", "").split()
        return date(int(year), MONTH_NUMBERS[month], int(day)).isoformat()
    except (ValueError, KeyError):
        return None


def suggest_events(body: str, *, auto_reply: bool = False) -> list[Suggestion]:
    """Only offer one distinct value per event kind. The operator records the event."""
    if auto_reply:
        return []
    lines = []
    for line in body[:16000].splitlines():
        if QUOTE_MARKER.match(line):
            break
        if line.strip() and not line.lstrip().startswith(">"):
            lines.append(line.strip())

    candidates: dict[str, dict[str, Suggestion]] = {}

    def add(kind: str, field: str, value: str | None, excerpt: str) -> None:
        if value:
            candidates.setdefault(kind, {}).setdefault(value, Suggestion(kind, field, value, excerpt))

    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n", "\n".join(lines)):
        if len(sentence) > 600:
            continue
        for match in TRACKING.finditer(sentence):
            identifier = match[1]
            if any(char.isdigit() for char in identifier):
                add("acknowledgement", "tracking_number", identifier, sentence)
        for match in RECEIPT.finditer(sentence):
            add("receipt", "event_date", _date_value(match[1]), sentence)
        if re.search(r"\b(?:extension|extend(?:ed|ing)?)\b", sentence, re.I):
            for match in EXTENSION.finditer(sentence):
                add("extension", "new_due_date", _date_value(match[1]), sentence)
        for match in FEE.finditer(sentence):
            amount = Decimal(match[1].replace(",", ""))
            add("fee_estimate", "amount", f"{amount:.2f}", sentence)
    return [next(iter(group.values())) for group in candidates.values() if len(group) == 1]
