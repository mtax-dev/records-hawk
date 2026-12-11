"""Case bundle export (ZIP with manifest, timeline and original evidence) and integrity verification."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from . import __version__
from .evidence import sha256
from .packs import get_pack
from .records_index import records_index
from .service import STATUSES, Hawk, event_label, utcnow

BUNDLE_FORMAT = "records-hawk-bundle/1"
BUNDLE_README = """Records Hawk case bundle
========================

manifest.json      case, agency route, pack version and the SHA-256 of every other file
timeline.txt/json  every recorded event in order, with evidence references
deadlines.json     all deadline estimates, including superseded ones, with their reason trail
filings.json       every filing attempt (email or manual handoff) and its state
correspondence.json inbound messages and how each was matched or linked
released-records.json released documents with file hashes and operator-supplied page, tab or row references
evidence/          original bytes exactly as stored (raw .eml files, attachments, uploads)

Check integrity with:  hawk verify-bundle <this-file.zip>
Deadlines are estimates, not legal advice. Raw evidence may contain personal information.
"""


def export_case(hawk: Hawk, case_id: int) -> tuple[str, bytes]:
    case = hawk.case(case_id)
    if not case:
        raise KeyError(case_id)
    agency = hawk.agency(case["agency_id"])
    pack = get_pack(case["jurisdiction"])
    root = f"records-hawk-{case['token']}"
    files: list[dict] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        def add(path: str, data: bytes, **meta) -> None:
            z.writestr(f"{root}/{path}", data)
            files.append({"path": path, "sha256": sha256(data), "size": len(data), **meta})

        evidence_paths = {}
        for ev in hawk.case_evidence(case_id):
            data = hawk.evidence.get(ev["sha256"])
            if sha256(data) != ev["sha256"]:
                raise RuntimeError(f"Evidence #{ev['id']} failed its hash check; run `hawk verify`.")
            path = f"evidence/{ev['id']:05d}-{ev['filename']}"
            evidence_paths[ev["id"]] = path
            add(path, data, evidence_id=ev["id"], kind=ev["kind"], source=ev["source"], parent_id=ev["parent_id"],
                content_type=ev["content_type"], description=ev["description"], stored_at=ev["created_at"])

        events = []
        lines = [f"Timeline for {case['token']}: {case['title']}", f"Agency: {agency['name']}",
                 f"Jurisdiction: {pack['name']} (pack {case['pack_version']})", ""]
        for e in hawk.events(case_id):
            item = {"id": e["id"], "date": e["event_date"], "kind": e["kind"], "label": event_label(e["kind"]),
                    "summary": e["summary"], "data": json.loads(e["data"]), "actor": e["actor"],
                    "recorded_at": e["created_at"], "evidence": evidence_paths.get(e["evidence_id"])}
            events.append(item)
            ref = f" [{item['evidence']}]" if item["evidence"] else ""
            lines.append(f"{e['event_date']}  {item['label']}: {e['summary']}{ref} ({e['actor']})")
        add("timeline.json", json.dumps(events, indent=2).encode())
        add("timeline.txt", ("\n".join(lines) + "\n").encode())
        add("deadlines.json", json.dumps(hawk.deadlines(case_id, active_only=False), indent=2).encode())
        add("filings.json", json.dumps([dict(f) for f in hawk.all("SELECT * FROM filings WHERE case_id=? ORDER BY id",
                                                                  (case_id,))], indent=2).encode())
        msgs = [{k: m[k] for k in ("id", "message_id", "in_reply_to", "refs", "subject", "from_addr", "to_addrs",
                                   "sent_date", "status", "match_reason", "auto_reply", "parse_error")}
                | {"raw": evidence_paths.get(m["evidence_id"])}
                for m in hawk.all("SELECT * FROM messages WHERE case_id=? ORDER BY id", (case_id,))]
        add("correspondence.json", json.dumps(msgs, indent=2).encode())
        add("released-records.json", json.dumps(records_index(hawk, case_id), indent=2).encode())
        add("README.txt", BUNDLE_README.encode())
        manifest = {
            "format": BUNDLE_FORMAT,
            "generator": f"Records Hawk {__version__}",
            "generated_at": utcnow(),
            "case": {k: case[k] for k in ("id", "token", "title", "status", "jurisdiction", "description", "date_from",
                                          "date_to", "record_format", "fee_cap", "created_at", "closed_at",
                                          "close_reason")} | {"status_label": STATUSES.get(case["status"])},
            "agency": {k: agency[k] for k in ("name", "role", "submission_method", "submission_email", "portal_url",
                                              "form_url", "appeal_method", "appeal_url", "source_url", "verified_on",
                                              "synthetic")},
            "pack": {"code": pack["code"], "case_pack_version": case["pack_version"], "current_version": pack["version"]},
            "files": files,
        }
        z.writestr(f"{root}/manifest.json", json.dumps(manifest, indent=2))
    return f"{root}.zip", buf.getvalue()


def verify_bundle(source: str | Path | bytes) -> list[str]:
    """Return a list of problems; an empty list means every listed file matches its hash."""
    problems: list[str] = []
    src = io.BytesIO(source) if isinstance(source, bytes) else source
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        manifests = [n for n in names if n.count("/") == 1 and n.endswith("/manifest.json")]
        if len(manifests) != 1:
            return ["bundle must contain exactly one <root>/manifest.json"]
        root = manifests[0].split("/")[0]
        manifest = json.loads(z.read(manifests[0]))
        if manifest.get("format") != BUNDLE_FORMAT:
            problems.append(f"unexpected format: {manifest.get('format')}")
        listed = set()
        for f in manifest.get("files", []):
            name = f"{root}/{f['path']}"
            listed.add(name)
            if name not in names:
                problems.append(f"missing: {f['path']}")
            elif sha256(z.read(name)) != f["sha256"]:
                problems.append(f"hash mismatch: {f['path']}")
        for extra in sorted(names - listed - {manifests[0], f"{root}/README.txt"}):
            problems.append(f"unlisted file: {extra}")
    return problems


def verify_store(hawk: Hawk) -> list[str]:
    return [f"evidence #{r['id']} ({r['filename']}) missing or altered"
            for r in hawk.all("SELECT id, sha256, filename FROM evidence") if not hawk.evidence.verify(r["sha256"])]
