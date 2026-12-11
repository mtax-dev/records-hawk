"""`hawk mail-check`: validate mail settings offline, or optionally log in to SMTP/IMAP without sending
or reading mail. Output never includes credentials, addresses, mailbox names or raw provider errors."""
from __future__ import annotations

import imaplib
import smtplib
import socket
import ssl

GUIDANCE = {
    "incomplete": "Set the missing RH_* variables for this transport.",
    "port": "Use a port between 1 and 65535 (SMTP 465/ssl or 587/starttls, IMAP 993).",
    "timeout": "Set RH_NET_TIMEOUT to a positive number of seconds.",
    "sender": "Set RH_MAIL_FROM to the single sender address authorized by your provider.",
    "tls": "TLS handshake failed: check host, port and RH_SMTP_SECURITY, and that the server certificate is valid.",
    "network": "Could not reach the server: check host, port, firewall and network.",
    "auth": "Login rejected: check the username and use an app password if your provider requires one.",
    "mailbox": "Login worked but the mailbox could not be opened read-only: check RH_IMAP_MAILBOX.",
    "error": "Unexpected failure; rerun later or check provider status.",
}


def _fail(kind: str, check: str) -> dict:
    return {"status": "fail", "check": check, "kind": kind, "hint": GUIDANCE[kind]}


def _offline(cfg, name: str) -> dict | None:
    """Return a failure/absent dict, or None when settings look complete and valid."""
    if name == "smtp":
        fields = {"RH_SMTP_HOST": cfg.smtp_host, "RH_SMTP_USER": cfg.smtp_user,
                  "RH_SMTP_PASSWORD": cfg.smtp_password, "RH_MAIL_FROM": cfg.mail_from}
        port = cfg.smtp_port
    else:
        fields = {"RH_IMAP_HOST": cfg.imap_host, "RH_IMAP_USER": cfg.imap_user,
                  "RH_IMAP_PASSWORD": cfg.imap_password, "RH_IMAP_MAILBOX": cfg.imap_mailbox}
        port = cfg.imap_port
    missing = [k for k, v in fields.items() if not v]
    absent = len(missing) == len(fields)
    if (name == "smtp" and absent and cfg.mail_mode != "live") or (
        name == "imap" and not any((cfg.imap_host, cfg.imap_user, cfg.imap_password))
    ):
        return {"status": "absent", "missing": missing}
    if missing:
        return {**_fail("incomplete", "config"), "missing": missing}
    if not 0 < port < 65536:
        return _fail("port", "config")
    if cfg.timeout <= 0:
        return _fail("timeout", "config")
    if name == "smtp":
        from .service import valid_email
        if not valid_email(cfg.mail_from):
            return _fail("sender", "config")
    return None


def _classify(exc: BaseException, auth_errors: tuple) -> str:
    if isinstance(exc, auth_errors):
        return "auth"
    if isinstance(exc, (ssl.SSLError, smtplib.SMTPNotSupportedError)):
        return "tls"
    if isinstance(exc, (OSError, socket.timeout)):
        return "network"
    return "error"


def _close(client, *methods: str) -> None:
    for m in methods:
        try:
            getattr(client, m)()
            return
        except Exception:
            continue


def _probe_smtp(cfg, smtp_factory=None) -> dict:
    from .mail import SMTPTransport
    client, phase = None, "connect"
    try:
        client = (smtp_factory or (lambda c: SMTPTransport(c)._connect()))(cfg)
        phase = "auth"
        client.login(cfg.smtp_user, cfg.smtp_password)  # authentication only: no MAIL/RCPT/DATA
        return {"status": "ok", "check": "auth"}
    except Exception as exc:  # noqa: BLE001 - classified, never echoed
        kind = _classify(exc, (smtplib.SMTPAuthenticationError,))
        if phase == "auth" and kind == "error" and isinstance(exc, smtplib.SMTPException):
            kind = "auth"
        return _fail(kind, phase)
    finally:
        if client is not None:
            _close(client, "quit", "close")


def _probe_imap(cfg, imap_factory=None) -> dict:
    from .inbound import _default_imap, select_imap_mailbox
    client, phase = None, "connect"
    try:
        client = (imap_factory or _default_imap)(cfg)
        phase = "auth"
        client.login(cfg.imap_user, cfg.imap_password)
        phase = "mailbox"
        typ, _ = select_imap_mailbox(client, cfg.imap_mailbox)
        if typ != "OK":
            return _fail("mailbox", phase)
        return {"status": "ok", "check": "mailbox-readonly"}
    except Exception as exc:  # noqa: BLE001
        kind = _classify(exc, ())
        if kind == "error" and isinstance(exc, imaplib.IMAP4.error):
            kind = "auth" if phase == "auth" else "mailbox"
        return _fail(kind, phase)
    finally:
        if client is not None:
            _close(client, "logout", "shutdown")


def check(cfg, transport: str = "all", connect: bool = False,
          smtp_factory=None, imap_factory=None) -> dict:
    names = ["smtp", "imap"] if transport == "all" else [transport]
    results = {}
    for name in names:
        res = _offline(cfg, name)
        if res is None:
            if connect:
                res = (_probe_smtp(cfg, smtp_factory) if name == "smtp" else _probe_imap(cfg, imap_factory))
            else:
                res = {"status": "configured", "check": "offline"}
        if name == "smtp":
            res["mail_mode"] = cfg.mail_mode
            if cfg.mail_mode == "sandbox":
                res["note"] = "RH_MAIL_MODE=sandbox keeps live sending disabled."
        results[name] = res
    explicit = transport != "all"
    statuses = [r["status"] for r in results.values()]
    ok = ("fail" not in statuses and (not explicit or "absent" not in statuses)
          and any(s != "absent" for s in statuses))
    if explicit and statuses == ["absent"]:
        results[transport].update(_fail("incomplete", "config"))
    return {"ok": ok, "mode": "connection" if connect else "offline", "transports": results}
