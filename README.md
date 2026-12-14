# Records Hawk | Open-source FOIA and public records request tracker

Records Hawk is a free, open-source public records request tracker for the U.S. Freedom of Information Act (FOIA), Pennsylvania Right-to-Know Law (RTKL), and New Jersey Open Public Records Act (OPRA). Find the responsible agency, draft and file a request, track response and appeal deadlines, and preserve the original correspondence and released records.

The self-hosted Python app runs locally at `127.0.0.1`. It supports reviewed email filing over SMTP, read-only IMAP and scheduled `.eml` intake, a guided portal handoff, iCalendar deadline reminders, and case bundles with SHA-256 verification. It has a synthetic demo and requires no model or cloud account.

Operators confirm each email filing and complete agency portal, signature, identity, and payment steps. Verify deadline estimates with the agency or appeal body.

## What changed in v0.2

- Search saved agency routes, official starter links, and optional FOIA.gov component metadata.
- Record an office's published time zone, receipt cutoff and open or closed dates. Download active deadlines as an `.ics` calendar.
- Import original mail from a watched folder. Review suggested receipt dates, tracking numbers, extensions and fees alongside the quoted source.
- Download structured filing details, index released documents with page or row references, and report outcomes for a filing pilot.
- In v0.2.1, run a no-send mail setup check and recover oversized IMAP emails from the Inbox without blocking later replies.

## Contents

- [Coordinating edits with Codex and Claude Code](#coordinating-edits-with-codex-and-claude-code)
- [Fast demo](#fast-demo)
- [Find the right agency and track FOIA deadlines](#find-the-right-agency-and-track-foia-deadlines)
- [Setup](#setup)
- [Mail configuration](#mail-configuration)
- [Gmail, Microsoft 365 and n8n email automation](docs/email-automation.md)
- [Scheduling the worker](#scheduling-the-worker)
- [Case lifecycle](#case-lifecycle)
- [Export released records and measure a pilot](#export-released-records-and-measure-a-pilot)
- [Jurisdiction matrix](#jurisdiction-matrix)
- [Adding a jurisdiction or agency](#adding-a-jurisdiction-or-agency)
- [Data locations and backups](#data-locations-and-backups)
- [Accessibility and use](#accessibility-and-use)
- [Tests](#tests)
- [Frequently asked questions](#frequently-asked-questions)
- [Limits](#limits)
- [Security model](#security-model)
- [License and references](#license-and-references)

## Coordinating edits with Codex and Claude Code

Run `python3 claims/board.py status` from the repository root before editing. Reserve the paths you plan to change under a unique session ID. Start editing after the board returns your claim ID. Record the checks you ran when you close the claim. [Live claims board](https://github.com/mtax-dev/records-hawk/blob/coordination/claims/claims.md)

If another session holds an overlapping claim, coordinate with its owner. Get the repo owner's approval before releasing a stalled claim. The board is public, so use public-safe owner labels, paths, task summaries and evidence. [Claims workflow and commands](claims/README.md)

## Fast demo

```sh
git clone https://github.com/mtax-dev/records-hawk.git
cd records-hawk
python3 -m venv .venv && . .venv/bin/activate
pip install -e . && hawk demo
```

Open http://127.0.0.1:5000. The demo uses `./instance-demo` and always runs in sandbox mode. Its agencies are synthetic (`.example` domains). It includes:

- a filed Pennsylvania case with a threaded reply;
- a New Jersey draft that is blocked until an official form is attached;
- a denied federal case with an appeal draft;
- one unmatched message in the Inbox.

Mail it "sends" is written to `instance-demo/outbox/`.

Offline end-to-end check, which runs in a temporary directory with no network:

```sh
hawk sample
```

## Setup

You need Python 3.11 or later. Records Hawk uses Flask and uses pypdf to prefill the verified PA OOR form. On Windows, installation also includes the IANA time zone database.

```sh
pip install -e .            # or: pip install -e ".[test]"
hawk serve                  # http://127.0.0.1:5000, data in ./instance
```

On first run the dashboard shows an empty state. From there you can load the synthetic demo, or start from scratch:

1. **Jurisdictions:** read the rules and limits for each pack.
2. **Agencies → Add route:** copy the route from the agency's official page and record the source URL and date checked. You can also start from an official example link on the Jurisdictions page.
3. **New case:** fill in the agency, a specific description, the date range, format and fee cap, and requester details.
4. **Draft → Preview:** the preview is exactly what will be sent. File by email, or use the manual handoff.

| Variable | Default | Meaning |
|---|---|---|
| `RH_DATA_DIR` | `./instance` | Database, evidence, outbox and secret key |
| `RH_HOST` / `RH_PORT` | `127.0.0.1` / `5000` | Bind address. Non-loopback hosts are refused. |
| `RH_ALLOW_REMOTE` | unset | Set to `1` only behind your own authenticated TLS proxy |
| `RH_MAX_ATTACHMENT_MB` | `25` | Per-file attachment limit. The original email limit is about twice this value plus 1 MB. |
| `RH_MAIL_DROP_DIR` | unset | Optional local folder of original `.eml` files for scheduled intake |

### Upgrade from v0.1

Stop the server and scheduled worker, copy the full data directory, then install the new version in the existing environment. Open the app against the same data directory. SQLite adds the office calendar fields when the app starts and preserves the saved deadlines and original evidence.

## Find the right agency and track FOIA deadlines

1. Open **Agencies → Find an agency** and search by name, abbreviation or municipality. Results include saved routes and official starter links. Open the official directory if the starter list does not include your agency. Check the current form, submission method and contact before saving the route.
2. To add federal component names in bulk, download JSON from FOIA.gov's `agency_components` endpoint and import it from the official directories section. The importer keeps searchable names and source URLs. Check the agency's current intake before filing. [Federal component directory API](https://www.foia.gov/developer/) · [Pennsylvania Agency Open Records Officer search](https://www.openrecords.pa.gov/RTKL/AOROSearch.cfm) · [New Jersey OPRA Central](https://www.nj.gov/opra/)
3. Add the receiving office's verified time zone, cutoff or date overrides on its **Edit route** page. When recording a receipt with a supported timestamp, enter the office-local time as shown in the source. The deadline explanation records the effective date, the office rule and days skipped. For a date-only receipt, enter the date supplied by the receiving office.
4. Download the case's `.ics` calendar or all active deadlines from the dashboard. Events are all-day estimates with preparation reminders. Each event has a stable identifier, although update handling depends on your calendar client. Download a fresh copy after deadline changes.

## Mail configuration

All mail settings come from environment variables. Passwords are never stored in the database or shown in the UI.

For an approved mail provider, configure SMTP and IMAP below. For Gmail, Microsoft 365, or a workflow that exports mail, use the local `.eml` connector. [Email automation and provider setup](docs/email-automation.md)

Run `hawk mail-check` to validate configured SMTP and IMAP settings offline. Add `--connect` to test the configured logins over TLS. The connection check sends no email, opens IMAP read-only and reports settings errors without exposing credentials. [Pilot readiness steps](docs/email-automation.md#run-a-small-filing-pilot)

**Sandbox is the default.** In sandbox mode, filing writes the exact `.eml` to `<data>/outbox/` and reports "SANDBOX: nothing was delivered". Live sending needs `RH_MAIL_MODE=live` and every SMTP field.

```sh
export RH_MAIL_MODE=live
export RH_SMTP_HOST=smtp.yourprovider.example
export RH_SMTP_PORT=465               # 465 = implicit TLS; 587 with RH_SMTP_SECURITY=starttls
export RH_SMTP_SECURITY=ssl           # ssl | starttls (plaintext is not supported)
export RH_SMTP_USER=you@yourprovider.example
export RH_SMTP_PASSWORD='app-password'
export RH_MAIL_FROM=you@yourprovider.example

export RH_IMAP_HOST=imap.yourprovider.example
export RH_IMAP_PORT=993               # IMAP over TLS only
export RH_IMAP_USER=you@yourprovider.example
export RH_IMAP_PASSWORD='app-password'
export RH_IMAP_MAILBOX=INBOX
export RH_KNOWN_RECIPIENTS=you@yourprovider.example   # mail to other addresses goes to review
export RH_PLUS_ADDRESSING=1           # optional: Reply-To you+rh-abc123@… carries the case token
```

### Sending

- **One explicit action per message.** You must preview the draft, tick a confirmation box and press Send. The preview's fingerprint must still match, so any edit after preview blocks the send.
- **The message is fixed before sending.** The Message-ID, Date and raw bytes are fixed and stored as evidence before any connection opens. Retries send exactly those bytes.
- **Each draft can be filed only once.** A unique database index enforces this, and an atomic `prepared/failed → sending` claim stops concurrent sends.
- **Outcomes:**
  - `failed`: the message was rejected or could not reach the submission stage. A retry uses the original message and the same transport type.
  - `ambiguous`: there was a timeout or disconnect after DATA began, or a send was interrupted (the worker flags `sending` older than 15 minutes). Retry is blocked. Choose "It was delivered" or "It was not delivered" with a note, or type `RESEND` to send the same Message-ID again.
- **Live mail mode blocks synthetic demo agencies.**

### Receiving

- **Import:** use the Inbox's `.eml` import, `hawk import-eml`, or IMAP sync (read-only `SELECT` and `BODY.PEEK[]`, tracked by UIDVALIDITY and last UID).
- **Matching:** a message attaches to a case only when one of these identifies exactly one case:
  - `In-Reply-To` or `References` matches a Message-ID that Records Hawk sent or already linked;
  - an `RH-XXXXXX` token appears in the subject;
  - a `+rh-xxxxxx` plus-address appears in the recipients.

  Anything that points to several cases, points to none, or was sent to an unconfigured mailbox goes to **Needs linking**.
- **Duplicates:** messages are deduplicated by raw SHA-256 and by Message-ID. Copies of your own sent messages are recognised and skipped.
- **Storage:** the raw message is always stored, even when parsing fails. Attachments are stored separately with safe filenames and SHA-256 hashes, within the size limit. HTML is converted to plain text and never rendered. Links are never fetched. Auto-replies and bounces are flagged and never start a clock.
- **Classification.** For a linked message, review any suggested date, tracking number, extension, or fee alongside the quoted source. Confirm and record the event only after checking the original.

## Scheduling the worker

`hawk worker` does the following:

- flags interrupted sends as ambiguous;
- syncs IMAP, if configured;
- queues reminders;
- prints a short summary of the queue and upcoming deadlines.

It never sends mail. Example cron entry, every 30 minutes:

```cron
*/30 * * * * cd /path/to/records-hawk && RH_DATA_DIR=/path/to/instance .venv/bin/hawk worker --json >> worker.log 2>&1
```

To collect original messages exported by another application, add `--mail-drop /path/to/agency-mail` to the command or set `RH_MAIL_DROP_DIR`. Use `--no-imap` for file-only intake.

The worker queues three kinds of reminder:

- "due soon" (within 3 business days);
- "overdue";
- "no receipt recorded N days after filing", where N is set per pack.

Each reminder has a unique key, so re-runs never duplicate it, and it resolves itself when the deadline is superseded or the case closes. Other commands: `hawk due --json`, `hawk export CASE_ID --out case.zip`, `hawk verify` (checks every stored hash) and `hawk verify-bundle case.zip`.

## Case lifecycle

| Step | What you do | What Records Hawk records |
|---|---|---|
| Draft | Write a specific description, date range, format, fee cap or waiver, and requester details | Request draft from the pack template; you can export it as text or save a copy as evidence |
| Official form | Complete the agency's form, including any required declaration or signature. Upload it as "Completed official form" and attach it to the draft. For PA, upload the blank OOR standard PDF on the draft page to prefill a verified copy from the case. Review it, complete the remaining fields and include the request letter if referenced. | Form evidence with its hash. A route marked "form required" blocks email filing until the form is attached. |
| File | Send by email, or take the handoff checklist for a portal, mail or in-person submission | Raw `.eml` or the exact submitted text, the confirmation number or file, and the filing state |
| Receipt | Record the date the designated office received the request, and how you know it | **The response clock starts here and nowhere else.** The deadline card shows the rule, citation, trigger, skipped days, pack version and limitations. |
| Agency events | Acknowledgment, extension or changed due date (evidence required), fee estimate (compared with your cap), clarification, determination, records received | Status changes. A superseded estimate is kept in history. |
| No response | Record the date you checked for a response after the due date | PA and NJ appeal estimates start from the missed response due date. A later NJ response does not restart the GRC clock. Federal non-response adds no computed appeal deadline. |
| Follow-up / reply | Create a draft, preview it, send it or hand it off | Threaded with `In-Reply-To`/`References` |
| Appeal | Prepare your grounds and gather evidence. Use email where supported or the handoff checklist. For NJ GRC complaints, complete the official PDF yourself and follow the GRC's instructions for supporting documentation. | PA estimates 15 business days. NJ estimates 45 calendar days, rolled to the next business day. Federal tracks the date in the letter and flags an interval under 90 days. |
| Close | Choose a reason. You must confirm if deadlines are still open. | Bundle ZIP: `manifest.json` (with the SHA-256 of every file), timeline, deadlines, filings, correspondence and original evidence |

Statuses: draft, filed, awaiting response, extended, clarification, fee pending, granted, partial, denied, no response, records received, appeal filed, appeal decided, closed.

## Export released records and measure a pilot

The manual filing screen exports the exact draft, attachment metadata and route details as `records-hawk-handoff/1` JSON. Use it to prepare an agency portal submission and keep the confirmation with the case.

On an evidence item, tag a released bid tabulation, award notice, executed contract, purchase order or invoice and enter a page, worksheet or row reference. The case's `released-records.json` indexes these documents with their original file paths, SHA-256 hashes, and source references. The complete ZIP includes the same index and original bytes, ready for a downstream process such as a procurement or public spending analysis.

```sh
hawk pilot-report --since YYYY-MM-DD --json
hawk verify-bundle case.zip
```

The pilot report counts recorded filings, median time from case creation to recorded filing, automatic and manual reply links, and cases with released documents. The automatic-link share measures coverage among linked messages. Use a manual sample to measure accuracy. By default the case counts exclude synthetic agencies, and the filing counts exclude sandbox outbox messages. Add `--include-demo` to include them.

## Jurisdiction matrix

Packs were checked on 2026-12-11 (pack version `2026.12.11`). Each pack lists its official sources in `records_hawk/packs/*.json` and on the Jurisdictions page.

| | Federal FOIA | PA RTKL | NJ OPRA |
|---|---|---|---|
| Send to | Component FOIA office | Agency Open Records Officer | Agency custodian of records |
| Clock anchor | Receipt by the designated component | Receipt by the Open Records Officer | Receipt of a complete request by the custodian |
| Response estimate | 20 working days, 5 U.S.C. § 552(a)(6)(A)(i) | 5 business days, 65 P.S. § 67.901 | 7 business days, N.J.S.A. 47:1A-5(i) |
| Extensions | Agency notice only; never automatic | Agency notice; warns past 30 calendar days (§ 67.902) | Custodian notice only (14-day path, storage); never automatic |
| No response | Exhaustion note; no computed deadline | Deemed denial → appeal estimate | Deemed denial → GRC estimate |
| Appeal | Date stated in the determination letter | 15 business days to OOR (executive agencies) | 45 calendar days to the GRC, rolled to the next business day |
| Form | No universal form; agency intake | OOR standard form (agencies must accept it); optional prefill of the verified PDF | Agency-adopted official form |
| Official examples (links only) | EPA, DOJ OIP | PA Office of Administration, City of Bethlehem | NJ Department of Environmental Protection, City of Wildwood |

### Federal FOIA requests

Use the federal department or component that holds the records. Records Hawk tracks the component's receipt and lets you enter the appeal date from its determination letter. [How to make a federal FOIA request](https://www.foia.gov/how-to.html) · [DOJ statutory reference](https://www.justice.gov/oip/freedom-information-act-5-usc-552)

### Pennsylvania Right-to-Know requests

Find the public body's Agency Open Records Officer. Use the agency's instructions and the OOR standard request form where applicable. Records Hawk can prefill the verified OOR PDF and help assemble the request, response, and related evidence for an OOR appeal. [OOR request guide](https://www.openrecords.pa.gov/RTKL/HowToFile.cfm) · [OOR appeal filing guide](https://www.openrecords.pa.gov/Appeals/HowToFile.cfm)

### New Jersey OPRA requests

Locate the custodian and the form adopted by that agency. Records Hawk tracks the ordinary response estimate and retains evidence for the GRC complaint process. Review any statutory exception and complete the GRC's complaint form yourself if you choose that route. [GRC response timing](https://www.nj.gov/grc/public/complaints/time.html) · [GRC complaint form and instructions](https://nj.gov/grc/register/)

**Calendar.** The baseline skips weekends and observed federal holidays. Add state dates under **Settings → Closures** and office-specific exceptions on the agency route. Agency-specific rules apply to response estimates. Appeal estimates use the applicable jurisdiction settings and the appeal body's instructions. Calendar edits apply to new estimates and keep the historical calculation. [OPM federal holidays](https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/)

For portal and mail filings, bring the saved draft into line with the text you actually submitted before recording the handoff. Keep the receipt and any signed forms with the case. A sent message or portal confirmation may precede the designated office's receipt.

**Manual by design:**

- federal misrouting allowances, tolling and unusual circumstances;
- PA judicial, legislative and district-attorney appeal routes;
- NJ Superior Court actions;
- commercial-purpose and Daniel's Law questions;
- fee waivers;
- any eligibility or certification statement on an official form.

## Adding a jurisdiction or agency

**Agency route.** Use Agencies → Add route. Enter the request method:

- an email address, only if the official page says requests may be emailed to it;
- a portal URL;
- a postal address.

Enter any required form, the appeal route, and the official source URL. Confirm the date you checked it. A route older than a year shows a re-check warning. Starter links help you find the correct office, while your saved route records the actual destination.

**Jurisdiction pack.** Copy `records_hawk/packs/us-pa.json` to a new file and edit it:

- `code` and `version`;
- `sources`, using official URLs;
- `receipt_anchor`;
- `response` (business days and citation);
- `extension`;
- `no_response` (`appeal_from_deemed_denial`);
- `appeal`: `mode` is `stated`, `business` or `calendar_roll`, with `days`, `citation`, `body` and `url`;
- `followup_after_days`;
- `form`;
- `calendar_note`;
- `limitations`;
- `templates` (`$title`, `$token`, `$agency_name`, `$description`, `$date_range`, `$record_format`, `$fee_paragraph`, `$requester_block`, `$filed_on`, `$receipt_line`, `$notice_on`);
- `example_agencies`, as official links only.

`validate_pack` runs at load. Add golden date cases to `tests/test_rules.py`. Bump `version` whenever the rules change: each case keeps the pack version it was created with, and each estimate stores the version it used.

## Data locations and backups

```
<RH_DATA_DIR>/
  records-hawk.sqlite3   metadata, timeline, deadlines, filings (SQLite WAL)
  evidence/sha256/ab/…   content-addressed, read-only files (raw mail, attachments, uploads)
  outbox/                sandbox .eml output
  secret_key             session/CSRF key (0600)
```

To back up, stop the server and copy the whole data directory, or use `sqlite3 records-hawk.sqlite3 ".backup backup.sqlite3"` and copy `evidence/`. `hawk verify` checks every evidence file against its recorded hash. Per-case bundles from Export are self-verifying (`hawk verify-bundle`).

The data directory contains personal information and agency records. Keep it on an encrypted disk. Never commit it: `.gitignore` excludes `instance*/`.

## Accessibility and use

The UI is server-rendered HTML with no JavaScript. It has:

- semantic landmarks, a skip link, and visible focus outlines;
- labelled fields, with errors linked by `aria-describedby` and `aria-invalid`;
- status messages in an `aria-live` region;
- high-contrast colours, and tables that stack on small screens.

Every action reports success or a visible error. The dashboard shows "Needs attention" (problem sends, unlinked mail, reminders), deadlines due in the next 14 days, and each open case's next action. Inbox shows unmatched mail and matched mail that has not been classified yet.

## Tests

```sh
pip install -e ".[test]"
python -m pytest -q
hawk sample
```

The tests are deterministic. They use fixed dates, synthetic `.example` addresses, an in-memory mail transport, fake SMTP and IMAP clients, and an autouse guard that fails any non-loopback socket connection. They cover:

- golden deadline tables (holidays, closures, PA appeal, NJ closed last day, federal stated appeal date);
- preview-hash binding and the one-filing-per-draft rule;
- definite versus ambiguous SMTP outcomes, concurrent claims and interrupted sends;
- required forms and portal handoffs;
- thread and token matching, the review queue, wrong-mailbox mail, duplicate and own-outbound mail, HTML stripping, auto-replies, malformed and oversize mail, and IMAP UID and UIDVALIDITY idempotency;
- CSRF, the loopback and Host-header guard, and a full HTTP workflow from agency setup to a closed, verified bundle;
- rendering of every demo page;
- bundle tamper detection.

The optional GitHub Actions workflow is `.github/workflows/test.yml`.

## Frequently asked questions

### Can I automate a Freedom of Information Act request?

Records Hawk prepares the request, sends an email filing after your confirmation, tracks the agency receipt and deadline, imports agency replies, and prepares follow-ups and appeals. When an agency uses a portal or paper form, download the filing details and record your submission confirmation in Records Hawk.

### Which public records laws are supported?

The repository includes versioned federal FOIA, Pennsylvania RTKL and New Jersey OPRA rule packs. Use the jurisdiction matrix to see which clock starts the estimate, which forms apply, and where appeals go.

### Does the FOIA tracker require an email provider API key?

No API key is required for the sandbox, manual file import or ordinary SMTP and IMAP. Optional FOIA.gov metadata uses the API's access rules. Providers that require OAuth can use an authorized external workflow to export mail to the local drop.

### Can I import emails from Gmail or Microsoft Outlook?

Yes. Import an original `.eml` file in the Inbox or schedule a drop folder. The app uses the original reply headers and case references to match agency correspondence. [Gmail, Microsoft 365 and n8n setup](docs/email-automation.md)

### Can another tool read the exported records?

Yes. Each case ZIP contains a versioned JSON manifest, timeline, original records and a released records index. Use the file hashes to check the documents before importing them.

## Limits

- **One operator.** There are no user accounts. Access control is local loopback plus CSRF. Do not expose the app to a network.
- **No filing automation for portals.** Records Hawk produces a handoff checklist, and you capture the real confirmation.
- **Estimates only.** It does not apply tolling, misrouting, unusual circumstances or extensions without an agency notice you record. Calendars do not include state holidays unless you add them.
- **Plain-text email only.** Outbound mail is UTF-8 quoted-printable text. Inbound HTML is shown as text.
- **Fixed size limits.** Attachments over the limit are not extracted, but they stay inside the stored raw `.eml`.
- **IMAP reads one mailbox per worker run** (`RH_IMAP_MAILBOX`). The worker never moves or flags messages.

## Security model

- Binds to loopback. The server rejects non-loopback clients and Host headers (DNS rebinding), and every POST requires a session CSRF token.
- Security headers: CSP `default-src 'none'`, no frames, `nosniff`, `no-referrer`, `no-store`.
- Evidence is always served as an attachment download with `application/octet-stream`.
- Secrets stay in environment variables only. Logs and the CLI print IDs and states, never message bodies.

## License and references

MIT. Copyright (c) 2026 Records Hawk contributors. See [LICENSE](LICENSE). [docs/references.md](docs/references.md) lists the public projects that informed the design, which practical ideas were used, and the official legal sources.
