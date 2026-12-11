"""SQLite schema and connection helper. SQLite holds metadata; raw bytes live in the evidence store."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS agencies (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  submission_method TEXT NOT NULL,
  submission_email TEXT NOT NULL DEFAULT '',
  portal_url TEXT NOT NULL DEFAULT '',
  mailing_address TEXT NOT NULL DEFAULT '',
  form_url TEXT NOT NULL DEFAULT '',
  form_required INTEGER NOT NULL DEFAULT 0,
  appeal_method TEXT NOT NULL DEFAULT 'manual',
  appeal_email TEXT NOT NULL DEFAULT '',
  appeal_url TEXT NOT NULL DEFAULT '',
  appeal_notes TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL,
  verified_on TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '',
  synthetic INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY,
  token TEXT NOT NULL UNIQUE,
  jurisdiction TEXT NOT NULL,
  pack_version TEXT NOT NULL,
  agency_id INTEGER NOT NULL REFERENCES agencies(id),
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  requester_name TEXT NOT NULL,
  requester_email TEXT NOT NULL DEFAULT '',
  requester_address TEXT NOT NULL DEFAULT '',
  requester_phone TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL,
  date_from TEXT NOT NULL DEFAULT '',
  date_to TEXT NOT NULL DEFAULT '',
  record_format TEXT NOT NULL DEFAULT '',
  fee_cap TEXT NOT NULL DEFAULT '',
  fee_waiver_reason TEXT NOT NULL DEFAULT '',
  close_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  closed_at TEXT
);

CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY,
  case_id INTEGER REFERENCES cases(id),
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  filename TEXT NOT NULL,
  content_type TEXT NOT NULL,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,
  parent_id INTEGER REFERENCES evidence(id),
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_case ON evidence(case_id);

CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  kind TEXT NOT NULL,
  to_addr TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  attachment_ids TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'editing',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS filings (
  id INTEGER PRIMARY KEY,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  draft_id INTEGER NOT NULL REFERENCES drafts(id),
  kind TEXT NOT NULL,
  method TEXT NOT NULL,
  transport TEXT NOT NULL DEFAULT '',
  to_addr TEXT NOT NULL DEFAULT '',
  message_id TEXT UNIQUE,
  state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  content_sha256 TEXT NOT NULL,
  evidence_id INTEGER REFERENCES evidence(id),
  confirmation TEXT NOT NULL DEFAULT '',
  submitted_on TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
-- At most one filing per draft: a second click or a concurrent request cannot create a duplicate.
CREATE UNIQUE INDEX IF NOT EXISTS one_filing_per_draft ON filings(draft_id);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  case_id INTEGER REFERENCES cases(id),
  message_id TEXT NOT NULL DEFAULT '',
  in_reply_to TEXT NOT NULL DEFAULT '',
  refs TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '',
  from_addr TEXT NOT NULL DEFAULT '',
  to_addrs TEXT NOT NULL DEFAULT '',
  sent_date TEXT NOT NULL DEFAULT '',
  evidence_id INTEGER NOT NULL REFERENCES evidence(id),
  raw_sha256 TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  mailbox TEXT NOT NULL DEFAULT '',
  imap_uid INTEGER,
  status TEXT NOT NULL,
  match_reason TEXT NOT NULL DEFAULT '',
  classified INTEGER NOT NULL DEFAULT 0,
  auto_reply INTEGER NOT NULL DEFAULT 0,
  body_text TEXT NOT NULL DEFAULT '',
  parse_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_mid ON messages(message_id);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  kind TEXT NOT NULL,
  event_date TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}',
  evidence_id INTEGER REFERENCES evidence(id),
  actor TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_case ON events(case_id);

CREATE TABLE IF NOT EXISTS deadlines (
  id INTEGER PRIMARY KEY,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  kind TEXT NOT NULL,
  due_on TEXT,
  source TEXT NOT NULL,
  basis TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  superseded_reason TEXT NOT NULL DEFAULT '',
  event_id INTEGER REFERENCES events(id),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
  id INTEGER PRIMARY KEY,
  case_id INTEGER NOT NULL REFERENCES cases(id),
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  message TEXT NOT NULL,
  due_on TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL,
  resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS closures (
  id INTEGER PRIMARY KEY,
  day TEXT NOT NULL,
  jurisdiction TEXT NOT NULL DEFAULT '*',
  note TEXT NOT NULL,
  UNIQUE(day, jurisdiction)
);

-- Source-backed per-agency (office) calendar overrides; they take precedence over jurisdiction-wide closures
-- for that agency's response clock only. Appeal estimates keep using the jurisdiction calendar.
CREATE TABLE IF NOT EXISTS agency_days (
  id INTEGER PRIMARY KEY,
  agency_id INTEGER NOT NULL REFERENCES agencies(id),
  day TEXT NOT NULL,
  is_open INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL,
  source_url TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(agency_id, day)
);

CREATE TABLE IF NOT EXISTS imap_state (
  mailbox TEXT PRIMARY KEY,
  uidvalidity TEXT NOT NULL,
  last_uid INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS imap_oversize (
  id INTEGER PRIMARY KEY,
  mailbox TEXT NOT NULL,
  uidvalidity TEXT NOT NULL,
  imap_uid INTEGER NOT NULL,
  size_bytes INTEGER NOT NULL,
  subject TEXT NOT NULL DEFAULT '',
  message_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  acknowledged_at TEXT,
  UNIQUE(mailbox, uidvalidity, imap_uid)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


# Additive v0.2 columns. Defaults keep existing routes on the previous (date-only, jurisdiction calendar) behavior.
ADDED_COLUMNS = {
    "agencies": {
        "time_zone": "TEXT NOT NULL DEFAULT ''",
        "receipt_cutoff": "TEXT NOT NULL DEFAULT ''",
        "cutoff_confirmed": "INTEGER NOT NULL DEFAULT 0",
        "office_source_url": "TEXT NOT NULL DEFAULT ''",
        "office_verified_on": "TEXT NOT NULL DEFAULT ''",
    },
}


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for table, cols in ADDED_COLUMNS.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in cols.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
