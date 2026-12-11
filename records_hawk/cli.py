"""`hawk` command line: serve the UI, run the scheduled worker, import mail, export and verify bundles."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from .config import LOOPBACK_HOSTS, Config


def _hawk(args, **overrides):
    from .service import Hawk
    cfg = Config.from_env(data_dir=args.data_dir)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return Hawk(cfg)


def _print(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))
    else:
        for k, v in obj.items():
            print(f"{k}: {v}")


def _serve(hawk, host: str, port: int) -> int:
    from .web import create_app
    if host not in LOOPBACK_HOSTS and not hawk.cfg.allow_remote:
        print(f"Refusing to bind {host}: records must not be exposed. Set RH_ALLOW_REMOTE=1 only behind your own "
              "authenticated, encrypted proxy.", file=sys.stderr)
        return 2
    print(f"Records Hawk on http://{host}:{port}  (data: {hawk.cfg.data_dir}, mail: "
          f"{'LIVE SMTP' if hawk.cfg.smtp_ready() else 'sandbox'})")
    create_app(hawk).run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
    return 0


def cmd_init(args) -> int:
    hawk = _hawk(args)
    print(f"Initialized {hawk.cfg.db_path}")
    return 0


def cmd_serve(args) -> int:
    hawk = _hawk(args)
    return _serve(hawk, args.host or hawk.cfg.host, args.port or hawk.cfg.port)


def cmd_demo(args) -> int:
    from .seed import seed_demo
    args.data_dir = args.data_dir or "instance-demo"
    # The demo never uses real mail, whatever the environment says.
    hawk = _hawk(args, mail_mode="sandbox", smtp_host="", imap_host="", known_recipients=())
    if hawk.is_empty():
        seed_demo(hawk)
        print(f"Seeded synthetic demo data in {hawk.cfg.data_dir}")
    else:
        print(f"Using existing demo data in {hawk.cfg.data_dir}")
    if args.no_serve:
        return 0
    return _serve(hawk, "127.0.0.1", args.port or 5000)


def cmd_worker(args) -> int:
    from .inbound import imap_sync
    from .mail import reconcile_stale
    from .mail_drop import import_drop
    from .reminders import due_summary, run_reminders
    hawk = _hawk(args)
    out: dict = {"stale_sends_marked_ambiguous": reconcile_stale(hawk)}
    status = 0
    if not args.no_imap:
        try:
            out["imap"] = imap_sync(hawk, limit=args.limit)
            if out["imap"].get("errors"):
                status = 1
        except Exception as exc:  # report, keep going with reminders
            out["imap"] = {"error": type(exc).__name__}
            status = 1
    drop = args.mail_drop or os.environ.get("RH_MAIL_DROP_DIR")
    if drop:
        try:
            out["mail_drop"] = import_drop(hawk, Path(drop).expanduser(), limit=args.limit)
            if out["mail_drop"].get("errors"):
                status = 1
        except (OSError, ValueError) as exc:
            out["mail_drop"] = {"error": type(exc).__name__}
            status = 1
    out["reminders"] = run_reminders(hawk)
    out["due_14_days"] = due_summary(hawk, 14)[:50]
    out["review_queue"] = hawk.one("SELECT COUNT(*) n FROM messages WHERE status='review'")["n"]
    out["oversized_pending"] = hawk.one("SELECT COUNT(*) n FROM imap_oversize WHERE acknowledged_at IS NULL")["n"]
    _print(out, args.json)
    return status


def cmd_due(args) -> int:
    from .reminders import due_summary
    rows = due_summary(_hawk(args), args.days)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['due_on']}  {r['token']}  {r['kind']:<8} {r['title']}")
        if not rows:
            print("Nothing due.")
    return 0


def cmd_import(args) -> int:
    from .inbound import import_raw
    hawk = _hawk(args)
    results = []
    for path in args.files:
        res = import_raw(hawk, Path(path).read_bytes(), source="cli", actor="cli")
        results.append({"file": path, **res})
    print(json.dumps(results, indent=2))
    return 0


def cmd_pilot_report(args) -> int:
    from .pilot import pilot_report
    _print(pilot_report(_hawk(args), args.since, args.include_demo), args.json)
    return 0


def cmd_export(args) -> int:
    from .export import export_case
    hawk = _hawk(args)
    name, blob = export_case(hawk, args.case_id)
    out = Path(args.out or name)
    out.write_bytes(blob)
    print(f"Wrote {out} ({len(blob)} bytes)")
    return 0


def cmd_verify(args) -> int:
    from .export import verify_store
    problems = verify_store(_hawk(args))
    print("\n".join(problems) if problems else "All evidence matches its SHA-256.")
    return 1 if problems else 0


def cmd_verify_bundle(args) -> int:
    from .export import verify_bundle
    problems = verify_bundle(Path(args.bundle))
    print("\n".join(problems) if problems else "Bundle OK: every file matches the manifest.")
    return 1 if problems else 0


def cmd_sample(args) -> int:
    from .journey import run_journey
    result = run_journey()
    _print(result if args.json else {"ok": result["ok"], **result["steps"]}, args.json)
    return 0 if result["ok"] else 1


def cmd_mail_check(args) -> int:
    from .mail_check import check
    try:
        cfg = Config.from_env(data_dir=args.data_dir)  # no database or files are touched
    except SystemExit as exc:
        _print({"ok": False, "config_error": str(exc)}, args.json)
        return 1
    result = check(cfg, transport=args.transport, connect=args.connect)
    if args.json:
        _print(result, True)
    else:
        print(f"mail-check: {'OK' if result['ok'] else 'FAILED'}" +
              (" (connection check)" if args.connect else " (offline)"))
        for name, r in result["transports"].items():
            extra = f" [{r['check']}]" if r.get("check") else ""
            print(f"  {name}: {r['status']}{extra}" + (f" missing {', '.join(r['missing'])}" if r.get("missing") else ""))
            for key in ("hint", "note"):
                if r.get(key):
                    print(f"    {r[key]}")
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="hawk", description="Records Hawk: local public-records request tracker.")
    p.add_argument("--data-dir", help="Data directory (default: $RH_DATA_DIR or ./instance)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Create the database").set_defaults(fn=cmd_init)
    s = sub.add_parser("serve", help="Run the web UI on localhost")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("demo", help="Seed synthetic demo data (in ./instance-demo) and serve it")
    s.add_argument("--port", type=int)
    s.add_argument("--no-serve", action="store_true")
    s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("worker", help="Scheduled job: sync or import mail, check filings and queue reminders")
    s.add_argument("--no-imap", action="store_true")
    s.add_argument("--mail-drop", help="Import original .eml files from this folder (or set RH_MAIL_DROP_DIR)")
    s.add_argument("--limit", type=int, default=200, help="Maximum messages per mail source per run")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_worker)
    s = sub.add_parser("due", help="List deadlines due soon")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_due)
    s = sub.add_parser("pilot-report", help="Summarize request filing, reply intake and returned records")
    s.add_argument("--since", type=date.fromisoformat, help="Earliest case creation date (YYYY-MM-DD)")
    s.add_argument("--include-demo", action="store_true", help="Include cases filed to the synthetic demo agencies")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_pilot_report)
    s = sub.add_parser("import-eml", help="Import .eml files into the inbox")
    s.add_argument("files", nargs="+")
    s.set_defaults(fn=cmd_import)
    s = sub.add_parser("export", help="Export a case bundle ZIP")
    s.add_argument("case_id", type=int)
    s.add_argument("--out")
    s.set_defaults(fn=cmd_export)
    sub.add_parser("verify", help="Check every stored evidence file against its hash").set_defaults(fn=cmd_verify)
    s = sub.add_parser("verify-bundle", help="Check an exported bundle ZIP")
    s.add_argument("bundle")
    s.set_defaults(fn=cmd_verify_bundle)
    s = sub.add_parser("sample", help="Run the offline synthetic journey in a temp directory")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_sample)
    s = sub.add_parser("mail-check", help="Validate mail settings; --connect logs in without sending or reading mail")
    s.add_argument("--connect", action="store_true", help="Log in to SMTP and open IMAP read-only")
    s.add_argument("--transport", choices=("all", "smtp", "imap"), default="all")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_mail_check)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
