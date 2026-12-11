"""Offline agency discovery: ranks saved routes, the packs' official starter examples and optional operator-imported
FOIA.gov metadata by name, alias and city. No network lookup, scraping or submission happens here. Results only
prefill a route form; the operator checks the live official page and attests before saving."""
from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from .packs import all_packs

STOPWORDS = {"of", "the", "and", "for", "a", "an", "to", "in", "on", "at", "us", "u", "s"}
FOIA_IMPORT_FILE = "foia-gov-metadata.json"
FOIA_IMPORT_MAX = 5000
FOIA_LOOKUP = "https://www.foia.gov/agency-search.html"
FOIA_NOTE = ("FOIA.gov API metadata (operator-imported). Not a filing route: confirm the component's current "
             "intake on its official FOIA page before saving.")


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if t not in STOPWORDS]


def score(query: str, name: str, aliases: list[str] | tuple[str, ...] = (), city: str = "") -> int:
    """Priority: exact name/alias > name prefix > exact city > all meaningful tokens > some tokens. 0 = no match."""
    q = " ".join(tokens(query))
    if not q:
        return 0
    labels = [" ".join(tokens(x)) for x in [name, *aliases]]
    if q in labels:
        return 100
    if any(lbl.startswith(q) for lbl in labels):
        return 80
    if city and q == " ".join(tokens(city)):
        return 60
    hay = set(tokens(" ".join([name, *aliases, city])))
    qt = set(q.split())
    hits = len(qt & hay)
    if hits == len(qt):
        return 40 + hits
    return 10 * hits if hits * 2 >= len(qt) else 0


def foia_entries(hawk) -> list[dict]:
    path = hawk.cfg.data_dir / FOIA_IMPORT_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _uri(value) -> str:
    uri = value.get("uri", "") if isinstance(value, dict) else value
    if not isinstance(uri, str) or any(ord(char) < 32 for char in uri):
        return FOIA_LOOKUP
    try:
        url = urlsplit(uri)
        if url.scheme == "https" and url.hostname and url.username is None:
            return uri
    except ValueError:
        pass
    return FOIA_LOOKUP


def import_foia_metadata(hawk, blob: bytes) -> int:
    """Store names and official https website links from an operator-supplied FOIA.gov agency-components JSON
    export. Emails, addresses and submission fields are deliberately dropped: metadata is never a filing route."""
    from .service import ValidationError
    if len(blob) > 5 * 1048576:
        raise ValidationError({"file": "The metadata file is larger than 5 MB."})
    try:
        doc = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValidationError({"file": "Not a JSON file."}) from None
    included = doc.get("included", []) if isinstance(doc, dict) else []
    parents = {}
    for item in included if isinstance(included, list) else []:
        if isinstance(item, dict) and item.get("type") == "agency" and isinstance(item.get("id"), str):
            attrs = item.get("attributes")
            if isinstance(attrs, dict):
                parents[item["id"]] = attrs
    items = doc.get("data", []) if isinstance(doc, dict) and "data" in doc else doc
    if isinstance(items, dict):
        items = [items]
    out, seen = [], set()
    for item in items if isinstance(items, list) else []:
        attrs = item.get("attributes", item) if isinstance(item, dict) else {}
        if not isinstance(attrs, dict):
            continue
        title = attrs.get("title") or attrs.get("name")
        if not isinstance(title, str) or not title.strip():
            continue
        name = title.strip()[:200]
        relationships = item.get("relationships")
        agency = relationships.get("agency") if isinstance(relationships, dict) else None
        relation = agency.get("data") if isinstance(agency, dict) else None
        parent_id = relation.get("id") if isinstance(relation, dict) else None
        parent = parents.get(parent_id, {}) if isinstance(parent_id, str) else {}
        parent_name = parent.get("name")
        if isinstance(parent_name, str) and parent_name.strip() and parent_name.casefold() not in name.casefold():
            name = f"{name} ({parent_name.strip()[:120]})"
        website = _uri(attrs.get("website"))
        identifier = item.get("id")
        key = identifier if isinstance(identifier, str) and identifier else (name, website)
        if key in seen:
            continue
        seen.add(key)
        aliases = [value.strip()[:40] for value in (attrs.get("abbreviation"), parent.get("abbreviation"))
                   if isinstance(value, str) and value.strip()]
        out.append({"name": name, "aliases": aliases, "source_url": website})
        if len(out) >= FOIA_IMPORT_MAX:
            break
    if not out:
        raise ValidationError({"file": "No agency components with a name were found."})
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=hawk.cfg.data_dir, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            json.dump(out, file)
        temporary.replace(hawk.cfg.data_dir / FOIA_IMPORT_FILE)
    finally:
        temporary.unlink(missing_ok=True)
    return len(out)


def search(hawk, query: str, jurisdiction: str = "", limit: int = 25) -> list[dict]:
    results = []
    for a in hawk.agencies(jurisdiction or None):
        s = score(query, a["name"])
        if s:
            results.append({"origin": "saved", "score": s + 1, "name": a["name"], "jurisdiction": a["jurisdiction"],
                            "agency_id": a["id"], "source_url": a["source_url"], "verified_on": a["verified_on"]})
    for code, pack in all_packs().items():
        if jurisdiction and code != jurisdiction:
            continue
        for idx, ex in enumerate(pack["example_agencies"]):
            s = score(query, ex["name"], ex.get("aliases", []), ex.get("city", ""))
            if s:
                results.append({"origin": "starter", "score": s, "name": ex["name"], "jurisdiction": code,
                                "example": f"{code}:{idx}", "source_url": ex["official_url"],
                                "portal_url": ex.get("portal_url", ""), "notes": ex.get("notes", "")})
    if jurisdiction in ("", "us-federal"):
        for idx, e in enumerate(foia_entries(hawk)):
            s = score(query, e["name"], e["aliases"])
            if s:
                results.append({"origin": "foia_gov", "score": s - 1, "name": e["name"], "jurisdiction": "us-federal",
                                "foia": idx, "source_url": e["source_url"], "notes": FOIA_NOTE})
    results.sort(key=lambda r: (-r["score"], r["name"]))
    return results[:limit]


def prefill(hawk, example: str = "", foia: str = "") -> dict:
    """Form values for a new route from a starter example or imported metadata. Never sets verification or
    attestation: the operator must check the live official page first."""
    if ":" in example:
        code, _, idx = example.partition(":")
        pack = all_packs().get(code)
        if pack and idx.isdigit() and int(idx) < len(pack["example_agencies"]):
            ex = pack["example_agencies"][int(idx)]
            return dict(jurisdiction=code, name=ex["name"], role=ex["role"], submission_method=ex["submission_method"],
                        source_url=ex["official_url"], appeal_url=ex.get("appeal_url", ""),
                        notes=ex.get("notes", ""), portal_url=ex.get("portal_url", ""),
                        form_url=pack["form"]["url"] if code != "us-federal" else "")
    entries = foia_entries(hawk) if foia.isdigit() else []
    if entries and int(foia) < len(entries):
        e = entries[int(foia)]
        return dict(jurisdiction="us-federal", name=e["name"], role="Component FOIA office",
                    source_url=e["source_url"], notes=FOIA_NOTE)
    return {}
