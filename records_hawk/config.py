"""Environment-driven configuration. Secrets live only in the environment, never in the database."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _int(env: dict, key: str, default: int) -> int:
    try:
        return int(env.get(key, "") or default)
    except ValueError:
        raise SystemExit(f"{key} must be an integer")


@dataclass
class Config:
    data_dir: Path
    mail_mode: str = "sandbox"  # "sandbox" (default, no network) or "live"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"  # "ssl" (implicit TLS) or "starttls"
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    mail_from: str = ""
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = field(default="", repr=False)
    imap_mailbox: str = "INBOX"
    known_recipients: tuple[str, ...] = ()
    plus_addressing: bool = False
    max_attachment_bytes: int = 25 * 1024 * 1024
    max_outbound_bytes: int = 20 * 1024 * 1024
    timeout: int = 30
    host: str = "127.0.0.1"
    port: int = 5000
    allow_remote: bool = False

    @classmethod
    def from_env(cls, env: dict | None = None, data_dir: str | Path | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        mb = _int(env, "RH_MAX_ATTACHMENT_MB", 25)
        recipients = tuple(
            a.strip().lower() for a in env.get("RH_KNOWN_RECIPIENTS", "").split(",") if a.strip()
        )
        cfg = cls(
            data_dir=Path(data_dir or env.get("RH_DATA_DIR") or "instance").resolve(),
            mail_mode=(env.get("RH_MAIL_MODE") or "sandbox").strip().lower(),
            smtp_host=env.get("RH_SMTP_HOST", ""),
            smtp_port=_int(env, "RH_SMTP_PORT", 465),
            smtp_security=(env.get("RH_SMTP_SECURITY") or "ssl").strip().lower(),
            smtp_user=env.get("RH_SMTP_USER", ""),
            smtp_password=env.get("RH_SMTP_PASSWORD", ""),
            mail_from=env.get("RH_MAIL_FROM", "").strip(),
            imap_host=env.get("RH_IMAP_HOST", ""),
            imap_port=_int(env, "RH_IMAP_PORT", 993),
            imap_user=env.get("RH_IMAP_USER", ""),
            imap_password=env.get("RH_IMAP_PASSWORD", ""),
            imap_mailbox=env.get("RH_IMAP_MAILBOX", "INBOX"),
            known_recipients=recipients,
            plus_addressing=env.get("RH_PLUS_ADDRESSING", "") == "1",
            max_attachment_bytes=mb * 1024 * 1024,
            timeout=_int(env, "RH_NET_TIMEOUT", 30),
            host=env.get("RH_HOST", "127.0.0.1"),
            port=_int(env, "RH_PORT", 5000),
            allow_remote=env.get("RH_ALLOW_REMOTE", "") == "1",
        )
        if cfg.mail_mode not in ("sandbox", "live"):
            raise SystemExit("RH_MAIL_MODE must be 'sandbox' or 'live'")
        if cfg.smtp_security not in ("ssl", "starttls"):
            raise SystemExit("RH_SMTP_SECURITY must be 'ssl' or 'starttls' (plaintext SMTP is not supported)")
        return cfg

    @property
    def db_path(self) -> Path:
        return self.data_dir / "records-hawk.sqlite3"

    @property
    def max_message_bytes(self) -> int:
        """Whole raw message limit: room for one max-size attachment after base64 plus headers."""
        return self.max_attachment_bytes * 2 + 1_000_000

    @property
    def evidence_dir(self) -> Path:
        return self.data_dir / "evidence"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    def smtp_ready(self) -> bool:
        return bool(self.mail_mode == "live" and self.smtp_host and self.smtp_user
                    and self.smtp_password and self.mail_from)

    def imap_ready(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)

    def known_addresses(self) -> set[str]:
        out = set(self.known_recipients)
        if self.mail_from:
            out.add(self.mail_from.lower())
        if "@" in self.imap_user:
            out.add(self.imap_user.lower())
        return out

    def summary(self) -> dict:
        """Non-secret summary for the settings page and CLI output."""
        return {
            "data_dir": str(self.data_dir),
            "mail_mode": self.mail_mode,
            "smtp": f"{self.smtp_host}:{self.smtp_port} ({self.smtp_security})" if self.smtp_host else "not configured",
            "smtp_ready": self.smtp_ready(),
            "mail_from": self.mail_from or "(not set)",
            "imap": f"{self.imap_host}:{self.imap_port} mailbox {self.imap_mailbox}" if self.imap_host else "not configured",
            "imap_ready": self.imap_ready(),
            "known_recipients": sorted(self.known_addresses()),
            "plus_addressing": self.plus_addressing,
            "max_attachment_mb": self.max_attachment_bytes // (1024 * 1024),
            "bind": f"{self.host}:{self.port}",
        }
