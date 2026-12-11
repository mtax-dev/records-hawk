"""Flask UI: local, single operator, server-rendered, no JavaScript. CSRF on every POST; loopback only by default."""
from __future__ import annotations

import hmac
import json
import secrets
from datetime import date
from urllib.parse import urlsplit

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for)

from . import discovery, inbound, mail, reminders
from .config import Config
from .export import export_case
from .ics import build_ics
from .handoff import handoff_data
from .pa_form import STANDARD_FORM, prefill_standard_form
from .packs import all_packs, get_pack
from .records_index import RECORD_TYPES, records_index, tag_record
from .reply_suggestions import suggest_events
from .seed import seed_demo
from .service import (APPEAL_METHODS, CLOSE_REASONS, DRAFT_KINDS, EVENT_KINDS, EVIDENCE_KINDS, RECEIPT_BASES,
                      STATUSES, SUBMISSION_METHODS, Hawk, ValidationError, event_label)

LOOPBACK = {"127.0.0.1", "::1"}


def create_app(hawk: Hawk | None = None, cfg: Config | None = None) -> Flask:
    hawk = hawk or Hawk(cfg or Config.from_env())
    app = Flask(__name__)
    app.config.update(SECRET_KEY=hawk.secret_key(), MAX_CONTENT_LENGTH=hawk.cfg.max_message_bytes + 1_000_000,
                      SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
    app.extensions["hawk"] = hawk
    mail.reconcile_stale(hawk)

    # ---- security plumbing --------------------------------------------
    @app.before_request
    def guard():
        if not hawk.cfg.allow_remote:
            try:
                host = urlsplit("//" + request.host).hostname
            except ValueError:
                abort(400)
            if request.remote_addr not in LOOPBACK or host not in LOOPBACK | {"localhost"}:
                abort(403)
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            sent = request.form.get("csrf_token", "")
            if not hmac.compare_digest(sent.encode(), session["csrf"].encode()):
                abort(400, "Missing or invalid CSRF token. Reload the page and try again.")

    @app.after_request
    def headers(resp: Response):
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self';"
                                " frame-ancestors 'none'; base-uri 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def inject():
        return {
            "csrf_token": lambda: session.get("csrf", ""),
            "STATUSES": STATUSES, "PACKS": all_packs(), "event_label": event_label,
            "mail_mode": "live" if hawk.cfg.smtp_ready() else "sandbox",
            "review_count": hawk.one("SELECT COUNT(*) n FROM messages WHERE status='review'")["n"],
            "today": hawk.today(),
        }

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(e):
        return render_template("error.html", error=e), e.code

    def fail(exc: ValidationError) -> None:
        for msg in exc.errors.values():
            flash(msg, "error")

    def upload(field: str = "file", kind_field: str = "upload_kind", default_kind: str = "other"):
        f = request.files.get(field)
        if not f or not f.filename:
            return None
        data = f.read(hawk.cfg.max_attachment_bytes + 1)
        return (f.filename, data, f.mimetype or "application/octet-stream",
                request.form.get(kind_field) or default_kind)

    def get_case(case_id: int):
        case = hawk.case(case_id)
        if not case:
            abort(404)
        return case

    # ---- dashboard / cases --------------------------------------------
    @app.get("/")
    def dashboard():
        cases = hawk.cases(include_closed=False)
        rows = [(c, hawk.next_action(c)) for c in cases]
        return render_template(
            "dashboard.html", empty=hawk.is_empty(), rows=rows, reminders=reminders.open_reminders(hawk),
            due=reminders.due_summary(hawk, 14),
            problem_filings=mail.filings(hawk, states=("ambiguous", "failed", "sending")),
            oversized_count=hawk.one("SELECT COUNT(*) n FROM imap_oversize WHERE acknowledged_at IS NULL")["n"],
            unclassified=hawk.all("SELECT m.*, c.token FROM messages m JOIN cases c ON c.id=m.case_id"
                                  " WHERE m.classified=0 AND m.status IN ('matched','linked') ORDER BY m.id"))

    @app.post("/demo/seed")
    def demo_seed():
        try:
            if hawk.cfg.mail_mode != "sandbox":
                raise ValidationError({"demo": "Start the demo separately with hawk demo."})
            seed_demo(hawk)
            flash("Synthetic demo data loaded. Nothing was sent; demo mail goes to the local outbox.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("dashboard"))

    @app.post("/worker/run")
    def worker_run():
        stale = mail.reconcile_stale(hawk)
        res = reminders.run_reminders(hawk)
        flash(f"Checked deadlines: {res['created']} new reminder(s), {stale} interrupted send(s) flagged.", "ok")
        return redirect(url_for("dashboard"))

    @app.post("/reminders/<int:rid>/dismiss")
    def reminder_dismiss(rid):
        reminders.dismiss(hawk, rid)
        return redirect(url_for("dashboard"))

    @app.get("/cases")
    def cases():
        rows = [(c, hawk.next_action(c), hawk.deadlines(c["id"])) for c in hawk.cases()]
        return render_template("cases.html", rows=rows)

    @app.route("/cases/new", methods=["GET", "POST"])
    def case_new():
        values = request.form.to_dict() if request.method == "POST" else {
            "jurisdiction": request.args.get("jurisdiction", ""), "agency_id": request.args.get("agency_id", "")}
        q = request.args.get("q", "").strip()[:100]
        errors = {}
        if request.method == "POST":
            try:
                cid = hawk.create_case(values)
                flash("Case created. Review the request draft below before filing.", "ok")
                return redirect(url_for("draft_edit", draft_id=hawk.drafts(cid)[0]["id"]))
            except ValidationError as exc:
                errors = exc.errors
        jur = values.get("jurisdiction")
        agencies = hawk.agencies(jur) if jur in all_packs() else []
        options = [(a["id"], f"{a['name']} — {SUBMISSION_METHODS[a['submission_method']]}") for a in agencies]
        results = discovery.search(hawk, q, jur) if q and jur in all_packs() else None
        return render_template("case_new.html", values=values, errors=errors, agencies=agencies, q=q,
                               results=results, search_page="case_new", fixed_jur=jur if jur in all_packs() else "",
                               agency_options=options, pack=all_packs().get(jur)), \
            (400 if errors else 200)

    @app.get("/cases/<int:case_id>")
    def case_detail(case_id):
        case = get_case(case_id)
        evidence = hawk.case_evidence(case_id)
        return render_template(
            "case.html", case=case, agency=hawk.agency(case["agency_id"]), pack=get_pack(case["jurisdiction"]),
            action=hawk.next_action(case), deadlines=hawk.deadlines(case_id),
            history=[d for d in hawk.deadlines(case_id, active_only=False) if not d["active"]],
            events=hawk.events(case_id), drafts=hawk.drafts(case_id), filings=mail.filings(hawk, case_id),
            evidence=evidence, ev_by_id={e["id"]: e for e in evidence},
            messages=hawk.all("SELECT * FROM messages WHERE case_id=? ORDER BY id", (case_id,)),
            EVENT_KINDS=EVENT_KINDS, EVIDENCE_KINDS=EVIDENCE_KINDS, DRAFT_KINDS=DRAFT_KINDS,
            CLOSE_REASONS=CLOSE_REASONS, SUBMISSION_METHODS=SUBMISSION_METHODS, APPEAL_METHODS=APPEAL_METHODS,
            stale=hawk.agency_stale(hawk.agency(case["agency_id"])))

    @app.post("/cases/<int:case_id>/evidence")
    def evidence_upload(case_id):
        get_case(case_id)
        up = upload(kind_field="kind")
        try:
            if not up:
                raise ValidationError({"file": "Choose a file to upload."})
            hawk.upload_evidence(case_id, up[0], up[1], up[2], up[3], request.form.get("description", ""))
            flash("Evidence stored (read-only, SHA-256 recorded).", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("case_detail", case_id=case_id) + "#evidence")

    @app.route("/cases/<int:case_id>/event", methods=["GET", "POST"])
    def event_form(case_id):
        case = get_case(case_id)
        kind = request.values.get("kind", "")
        if kind not in EVENT_KINDS:
            abort(404)
        message_id = request.values.get("message", type=int)
        message = hawk.one("SELECT * FROM messages WHERE id=? AND case_id=?", (message_id, case_id)) if message_id else None
        if message_id and message is None:
            abort(404)
        values = request.form.to_dict() if request.method == "POST" else {"event_date": hawk.today().isoformat()}
        suggestion = None
        if request.method == "GET" and message and request.args.get("suggested") == "1" and not message["classified"]:
            suggestion = next((item for item in suggest_events(message["body_text"], auto_reply=message["auto_reply"])
                               if item.kind == kind), None)
            if suggestion:
                values[suggestion.field] = suggestion.value
                if suggestion.kind == "receipt":
                    values["receipt_basis"] = "agency_ack"
        errors = {}
        if request.method == "POST":
            try:
                _, warnings = hawk.record_event(case_id, kind, values, upload(default_kind="agency_letter"),
                                                message_row_id=message_id)
                flash(f"Recorded: {EVENT_KINDS[kind]['label']}.", "ok")
                for w in warnings:
                    flash(w, "warn")
                return redirect(url_for("case_detail", case_id=case_id))
            except ValidationError as exc:
                errors = exc.errors
        return render_template("event_form.html", case=case, kind=kind, spec=EVENT_KINDS[kind], values=values,
                               errors=errors, pack=get_pack(case["jurisdiction"]), evidence=hawk.case_evidence(case_id),
                               message=message, suggestion=suggestion,
                               response=hawk.active_deadline(case_id, "response"), RECEIPT_BASES=RECEIPT_BASES,
                               EVIDENCE_KINDS=EVIDENCE_KINDS), (400 if errors else 200)

    @app.post("/cases/<int:case_id>/drafts")
    def draft_create(case_id):
        get_case(case_id)
        try:
            did = hawk.create_draft(case_id, request.form.get("kind", ""))
            return redirect(url_for("draft_edit", draft_id=did))
        except ValidationError as exc:
            fail(exc)
            return redirect(url_for("case_detail", case_id=case_id))

    @app.post("/cases/<int:case_id>/close")
    def case_close(case_id):
        get_case(case_id)
        try:
            hawk.close_case(case_id, request.form.get("reason", ""), request.form.get("note", ""),
                            bool(request.form.get("acknowledge_open")))
            flash("Case closed. Export the bundle to keep a portable copy.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("case_detail", case_id=case_id) + "#close")

    @app.get("/cases/<int:case_id>/export")
    def case_export(case_id):
        get_case(case_id)
        name, blob = export_case(hawk, case_id)
        return Response(blob, mimetype="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/cases/<int:case_id>/released-records.json")
    def case_records_index(case_id):
        case = get_case(case_id)
        return Response(json.dumps(records_index(hawk, case_id), indent=2) + "\n",
                        mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{case["token"]}-released-records.json"'})

    # ---- drafts / filing ------------------------------------------------
    def get_draft(draft_id: int):
        d = hawk.draft(draft_id)
        if not d:
            abort(404)
        return d

    @app.route("/drafts/<int:draft_id>", methods=["GET", "POST"])
    def draft_edit(draft_id):
        d = get_draft(draft_id)
        errors, values = {}, dict(d)
        values["attachment_ids"] = json.loads(d["attachment_ids"])
        if request.method == "POST":
            values = request.form.to_dict()
            values["attachment_ids"] = request.form.getlist("attachment_ids")
            try:
                hawk.update_draft(draft_id, values)
                flash("Draft saved. Check the exact preview before filing.", "ok")
                return redirect(url_for("draft_preview", draft_id=draft_id))
            except ValidationError as exc:
                errors = exc.errors
                values["attachment_ids"] = [int(x) for x in values["attachment_ids"] if x.isdigit()]
        case = hawk.case(d["case_id"])
        return render_template("draft_edit.html", d=d, values=values, errors=errors, case=case,
                               agency=hawk.agency(case["agency_id"]), pack=get_pack(case["jurisdiction"]),
                               evidence=hawk.case_evidence(d["case_id"]), EVIDENCE_KINDS=EVIDENCE_KINDS,
                               DRAFT_KINDS=DRAFT_KINDS, pa_standard_form=STANDARD_FORM), (400 if errors else 200)

    @app.post("/drafts/<int:draft_id>/prefill-pa-form")
    def draft_prefill_pa(draft_id):
        draft = get_draft(draft_id)
        case = get_case(draft["case_id"])
        if case["jurisdiction"] != "us-pa" or draft["kind"] != "request":
            abort(404)
        form = request.files.get("blank_form")
        if not form:
            flash("Choose the blank Pennsylvania standard request PDF.", "error")
            return redirect(url_for("draft_edit", draft_id=draft_id) + "#pa-form")
        case_fields = hawk.template_vars(case)
        description = case_fields["description"] + "\nDate range: " + case_fields["date_range"]
        record_format = case_fields["record_format"].lower()
        try:
            filled = prefill_standard_form(
                form.read(1024 * 1024),
                agency=case_fields["agency_name"],
                requester=case["requester_name"],
                email=case["requester_email"],
                description=description,
                fee_limit=case["fee_cap"],
                electronic=bool(case["requester_email"]) and
                any(word in record_format for word in ("electronic", "email", "pdf", "csv", "excel")),
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("draft_edit", draft_id=draft_id) + "#pa-form")
        return Response(
            filled, mimetype="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="pa-rtkl-review.pdf"'},
        )

    @app.get("/drafts/<int:draft_id>/preview")
    def draft_preview(draft_id):
        get_draft(draft_id)
        return render_template("preview.html", p=hawk.preview(draft_id), DRAFT_KINDS=DRAFT_KINDS,
                               filing=hawk.one("SELECT * FROM filings WHERE draft_id=?", (draft_id,)))

    @app.post("/drafts/<int:draft_id>/send")
    def draft_send(draft_id):
        d = get_draft(draft_id)
        try:
            state = mail.file_by_email(hawk, draft_id, request.form.get("preview_hash", ""),
                                       bool(request.form.get("confirm")))
            flash({"sent": "Filed. " + ("SANDBOX: written to the local outbox only; nothing was delivered."
                                        if hawk.transport.name == "sandbox" else "Accepted by the SMTP server."),
                   "failed": "Not delivered (the server rejected it or could not be reached). You can retry.",
                   "ambiguous": "Outcome unknown: the agency may have received it. Resolve it on the case page "
                                "before resending."}[state], "ok" if state == "sent" else "error")
        except ValidationError as exc:
            fail(exc)
            return redirect(url_for("draft_preview", draft_id=draft_id))
        return redirect(url_for("case_detail", case_id=d["case_id"]) + "#filings")

    @app.route("/drafts/<int:draft_id>/handoff", methods=["GET", "POST"])
    def draft_handoff(draft_id):
        d = get_draft(draft_id)
        errors, values = {}, {"submitted_on": hawk.today().isoformat()}
        if request.method == "POST":
            values = request.form.to_dict()
            try:
                mail.record_manual_filing(hawk, draft_id, values, upload())
                flash("Manual submission recorded with its confirmation.", "ok")
                return redirect(url_for("case_detail", case_id=d["case_id"]))
            except ValidationError as exc:
                errors = exc.errors
        case = hawk.case(d["case_id"])
        return render_template("handoff.html", p=hawk.preview(draft_id), d=d, values=values, errors=errors,
                               agency=hawk.agency(case["agency_id"]), pack=get_pack(case["jurisdiction"]),
                               METHODS=mail.MANUAL_METHODS, DRAFT_KINDS=DRAFT_KINDS), (400 if errors else 200)

    @app.get("/drafts/<int:draft_id>/export.txt")
    def draft_export(draft_id):
        d = get_draft(draft_id)
        return Response(hawk.draft_text(draft_id), mimetype="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{d["kind"]}-draft-{draft_id}.txt"'})

    @app.get("/drafts/<int:draft_id>/handoff.json")
    def draft_handoff_json(draft_id):
        get_draft(draft_id)
        return Response(json.dumps(handoff_data(hawk, draft_id), indent=2) + "\n", mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="handoff-{draft_id}.json"'})

    @app.post("/drafts/<int:draft_id>/copy")
    def draft_copy(draft_id):
        d = get_draft(draft_id)
        hawk.save_draft_copy(draft_id)
        flash("Draft copy saved as evidence.", "ok")
        return redirect(url_for("case_detail", case_id=d["case_id"]) + "#evidence")

    @app.post("/filings/<int:filing_id>/retry")
    def filing_retry(filing_id):
        f = hawk.one("SELECT * FROM filings WHERE id=?", (filing_id,)) or abort(404)
        try:
            state = mail.retry_filing(hawk, filing_id)
            flash(f"Retry result: {state}.", "ok" if state == "sent" else "error")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("case_detail", case_id=f["case_id"]) + "#filings")

    @app.post("/filings/<int:filing_id>/resolve")
    def filing_resolve(filing_id):
        f = hawk.one("SELECT * FROM filings WHERE id=?", (filing_id,)) or abort(404)
        try:
            state = mail.resolve_ambiguous(hawk, filing_id, request.form.get("action", ""),
                                           request.form.get("note", ""), request.form.get("confirm_text", ""))
            flash(f"Filing is now: {state}.", "ok" if state == "sent" else "warn")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("case_detail", case_id=f["case_id"]) + "#filings")

    # ---- inbox ------------------------------------------------------------
    @app.get("/inbox")
    def inbox():
        return render_template(
            "inbox.html",
            review=hawk.all("SELECT * FROM messages WHERE status='review' ORDER BY id DESC"),
            unclassified=hawk.all("SELECT m.*, c.token FROM messages m JOIN cases c ON c.id=m.case_id"
                                  " WHERE m.classified=0 AND m.status IN ('matched','linked') ORDER BY m.id DESC"),
            recent=hawk.all("SELECT m.*, c.token FROM messages m LEFT JOIN cases c ON c.id=m.case_id"
                            " ORDER BY m.id DESC LIMIT 30"),
            oversized=hawk.all("SELECT * FROM imap_oversize WHERE acknowledged_at IS NULL ORDER BY id DESC"),
            imap=hawk.cfg.imap_ready())

    @app.post("/inbox/import")
    def inbox_import():
        files = [f for f in request.files.getlist("file") if f and f.filename]
        if not files:
            flash("Choose one or more .eml files.", "error")
        for f in files:
            try:
                res = inbound.import_raw(hawk, f.read(hawk.cfg.max_message_bytes + 1))
                flash(f"{f.filename}: {res['status']} - {res['reason']}", "ok" if res["status"] == "matched" else "warn")
            except ValidationError as exc:
                fail(exc)
        return redirect(url_for("inbox"))

    @app.post("/inbox/sync")
    def inbox_sync():
        try:
            res = inbound.imap_sync(hawk)
            level = "error" if res.get("errors") else "warn" if res.get("oversized") else "ok"
            flash(f"IMAP sync: {res}", level)
        except Exception as exc:  # network/auth problems are shown, not raised
            flash(f"IMAP sync failed: {type(exc).__name__}", "error")
        return redirect(url_for("inbox"))

    @app.post("/inbox/oversized/<int:notice_id>/acknowledge")
    def inbox_oversize_acknowledge(notice_id):
        hawk.db.execute(
            "UPDATE imap_oversize SET acknowledged_at=CURRENT_TIMESTAMP WHERE id=? AND acknowledged_at IS NULL",
            (notice_id,),
        )
        hawk.db.commit()
        return redirect(url_for("inbox", _anchor="oversized"))

    @app.get("/messages/<int:mid>")
    def message_detail(mid):
        m = hawk.one("SELECT * FROM messages WHERE id=?", (mid,)) or abort(404)
        suggestions = suggest_events(m["body_text"], auto_reply=m["auto_reply"]) if m["case_id"] and not m["classified"] else []
        return render_template("message.html", msg=m, case=hawk.case(m["case_id"]) if m["case_id"] else None,
                               attachments=hawk.all("SELECT * FROM evidence WHERE parent_id=? ORDER BY id",
                                                    (m["evidence_id"],)),
                               raw=hawk.one("SELECT * FROM evidence WHERE id=?", (m["evidence_id"],)),
                               cases=hawk.cases(), EVENT_KINDS=EVENT_KINDS, suggestions=suggestions)

    @app.post("/messages/<int:mid>/link")
    def message_link(mid):
        try:
            inbound.link_message(hawk, mid, request.form.get("case_id", type=int) or 0, request.form.get("note", ""))
            flash("Linked to case. Classify it next.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("message_detail", mid=mid))

    @app.post("/messages/<int:mid>/ignore")
    def message_ignore(mid):
        try:
            inbound.ignore_message(hawk, mid, request.form.get("note", ""))
            flash("Marked as needing no action. The raw message is kept.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("inbox"))

    @app.post("/messages/<int:mid>/reviewed")
    def message_reviewed(mid):
        inbound.mark_classified(hawk, mid)
        flash("Marked as reviewed (no event recorded).", "ok")
        return redirect(url_for("inbox"))

    # ---- evidence -----------------------------------------------------------
    @app.get("/evidence/<int:eid>")
    def evidence_view(eid):
        ev = hawk.one("SELECT * FROM evidence WHERE id=?", (eid,)) or abort(404)
        text = None
        if ev["size"] <= 200_000 and (ev["content_type"].startswith("text/plain") or ev["filename"].endswith(".txt")):
            text = hawk.evidence.get(ev["sha256"]).decode("utf-8", "replace")
        tag = hawk.one("SELECT data FROM events WHERE evidence_id=? AND kind='record_tagged' ORDER BY id DESC LIMIT 1",
                       (eid,))
        return render_template("evidence.html", ev=ev, text=text, intact=hawk.evidence.verify(ev["sha256"]),
                               EVIDENCE_KINDS=EVIDENCE_KINDS, RECORD_TYPES=RECORD_TYPES,
                               label=json.loads(tag["data"]) if tag else {})

    @app.post("/evidence/<int:eid>/tag")
    def evidence_tag(eid):
        try:
            tag_record(hawk, eid, request.form.get("record_type", ""), request.form.get("locator", ""))
            flash("Record type and source reference saved.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("evidence_view", eid=eid) + "#released-record")

    @app.get("/evidence/<int:eid>/download")
    def evidence_download(eid):
        ev = hawk.one("SELECT * FROM evidence WHERE id=?", (eid,)) or abort(404)
        # Always a download, never rendered inline: agency HTML/PDF cannot run in this origin.
        return Response(hawk.evidence.get(ev["sha256"]), mimetype="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{ev["id"]}-{ev["filename"]}"'})

    # ---- agencies / jurisdictions / settings ---------------------------------
    @app.get("/agencies")
    def agencies():
        q, jur = request.args.get("q", "").strip()[:100], request.args.get("jurisdiction", "")
        jur = jur if jur in all_packs() else ""
        return render_template("agencies.html", agencies=hawk.agencies(), SUBMISSION_METHODS=SUBMISSION_METHODS,
                               stale={a["id"]: hawk.agency_stale(a) for a in hawk.agencies()}, q=q, jur=jur,
                               results=discovery.search(hawk, q, jur) if q else None,
                               foia_count=len(discovery.foia_entries(hawk)))

    @app.route("/agencies/new", methods=["GET", "POST"])
    @app.route("/agencies/<int:agency_id>/edit", methods=["GET", "POST"])
    def agency_form(agency_id=None):
        existing = hawk.agency(agency_id) if agency_id else None
        if agency_id and not existing:
            abort(404)
        errors = {}
        if request.method == "POST":
            values = request.form.to_dict()
            try:
                aid = hawk.save_agency(values, agency_id)
                flash("Agency route saved with its provenance.", "ok")
                destination = request.form.get("next", "")
                if destination.startswith("/") and not destination.startswith("//") and "\\" not in destination:
                    return redirect(destination)
                return redirect(url_for("agencies") + f"#agency-{aid}")
            except ValidationError as exc:
                errors = exc.errors
        elif existing:
            values = dict(existing)
            values["attest"] = ""
        else:
            values = {"jurisdiction": request.args.get("jurisdiction", ""), "appeal_method": "manual"}
            values.update(discovery.prefill(hawk, request.args.get("example", ""), request.args.get("foia", "")))
        return render_template("agency_form.html", values=values, errors=errors, agency_id=agency_id,
                               SUBMISSION_METHODS=SUBMISSION_METHODS, APPEAL_METHODS=APPEAL_METHODS,
                               prefilled=bool(request.args.get("example") or request.args.get("foia")),
                               office_days=hawk.agency_days(agency_id) if agency_id else [],
                               next=request.values.get("next", "")), (400 if errors else 200)

    @app.post("/agencies/<int:agency_id>/days")
    def agency_day_add(agency_id):
        try:
            hawk.add_agency_day(agency_id, request.form.to_dict())
            flash("Office override saved. New response estimates use it; existing estimates are unchanged.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("agency_form", agency_id=agency_id) + "#office-days")

    @app.post("/agencies/<int:agency_id>/days/<int:day_id>/delete")
    def agency_day_delete(agency_id, day_id):
        hawk.db.execute("DELETE FROM agency_days WHERE id=? AND agency_id=?", (day_id, agency_id))
        hawk.db.commit()
        flash("Office override removed. Existing estimates are unchanged.", "ok")
        return redirect(url_for("agency_form", agency_id=agency_id) + "#office-days")

    @app.post("/agencies/foia-import")
    def foia_import():
        f = request.files.get("file")
        try:
            if not f or not f.filename:
                raise ValidationError({"file": "Choose the FOIA.gov agency components JSON file."})
            n = discovery.import_foia_metadata(hawk, f.read(5 * 1048576 + 1))
            flash(f"Imported {n} FOIA.gov component names for local search. They are not filing routes.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("agencies"))

    def ics_response(body: str, name: str) -> Response:
        return Response(body, mimetype="text/calendar",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/deadlines.ics")
    def deadlines_ics():
        return ics_response(build_ics(hawk), "records-hawk-deadlines.ics")

    @app.get("/cases/<int:case_id>/deadlines.ics")
    def case_ics(case_id):
        case = get_case(case_id)
        return ics_response(build_ics(hawk, case_id), f"{case['token']}-deadlines.ics")

    @app.get("/jurisdictions")
    def jurisdictions():
        return render_template("jurisdictions.html")

    @app.get("/settings")
    def settings():
        return render_template("settings.html", summary=hawk.cfg.summary(),
                               closures=hawk.all("SELECT * FROM closures ORDER BY day"), errors={})

    @app.post("/settings/closures")
    def closure_add():
        try:
            hawk.add_closure(request.form.get("day", ""), request.form.get("jurisdiction", "*"),
                             request.form.get("note", ""))
            flash("Closure added. Deadlines computed from now on will skip it; existing estimates are unchanged.", "ok")
        except ValidationError as exc:
            fail(exc)
        return redirect(url_for("settings"))

    @app.post("/settings/closures/<int:cid>/delete")
    def closure_delete(cid):
        hawk.db.execute("DELETE FROM closures WHERE id=?", (cid,))
        hawk.db.commit()
        flash("Closure removed.", "ok")
        return redirect(url_for("settings"))

    return app
