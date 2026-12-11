"""Jurisdiction packs: versioned JSON files in records_hawk/packs/. See README "Adding a jurisdiction"."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

PACK_DIR = Path(__file__).parent / "packs"
REQUIRED_KEYS = {"code", "name", "short", "version", "checked_on", "law", "sources", "request_role",
                 "receipt_anchor", "response", "extension", "no_response", "appeal", "followup_after_days",
                 "form", "calendar_note", "limitations", "templates", "example_agencies"}
TEMPLATE_KEYS = {"request_subject", "request_body", "followup_subject", "followup_body",
                 "appeal_subject", "appeal_body"}


def validate_pack(pack: dict) -> list[str]:
    problems = [f"missing key: {k}" for k in sorted(REQUIRED_KEYS - pack.keys())]
    problems += [f"missing template: {k}" for k in sorted(TEMPLATE_KEYS - pack.get("templates", {}).keys())]
    mode = pack.get("appeal", {}).get("mode")
    if mode not in ("stated", "business", "calendar_roll"):
        problems.append(f"unknown appeal mode: {mode}")
    if pack.get("response", {}).get("unit") != "business":
        problems.append("response.unit must be 'business'")
    for ex in pack.get("example_agencies", []):
        if not str(ex.get("official_url", "")).startswith("https://"):
            problems.append(f"example agency without official https URL: {ex.get('name')}")
    for link in pack.get("directory_links", []):
        if not str(link.get("url", "")).startswith("https://"):
            problems.append(f"directory link without https URL: {link.get('label')}")
    return problems


@lru_cache(maxsize=None)
def all_packs() -> dict[str, dict]:
    packs = {}
    for path in sorted(PACK_DIR.glob("*.json")):
        pack = json.loads(path.read_text(encoding="utf-8"))
        problems = validate_pack(pack)
        if problems:
            raise ValueError(f"Invalid pack {path.name}: {'; '.join(problems)}")
        packs[pack["code"]] = pack
    return packs


def get_pack(code: str) -> dict:
    try:
        return all_packs()[code]
    except KeyError:
        raise KeyError(f"Unknown jurisdiction: {code}") from None
