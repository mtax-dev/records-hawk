# Automate FOIA, RTKL and OPRA email intake

Records Hawk can send a reviewed public records request over authenticated SMTP and collect its replies over IMAP. It also accepts original `.eml` files from Gmail, Microsoft 365, n8n, or another mailbox workflow. All intake paths share the same inbox, attachment storage, case matching, and review queue.

| Mail setup | Receive agency replies | Send requests |
|---|---|---|
| Mail provider supports an app password | Use Records Hawk's read-only IMAP worker | Use Records Hawk's SMTP preview and confirmation |
| Gmail or Google Workspace with an OAuth workflow | Export the original message to the local mail drop | Use SMTP if your account permits it, or send through your mail client and record the handoff |
| Microsoft 365 with modern authentication | Use a Power Automate flow to export the original message | Submit through Outlook and record the handoff, or use an authorized SMTP relay |
| Manual operation | Download the message as `.eml` and import it on the Inbox page | Use the approval screen or record a manual filing |

## SMTP and IMAP setup

Use a dedicated mailbox or folder for public records. Set the mail variables for both `hawk serve` and the scheduled `hawk worker` process. Start in sandbox mode, then verify the sender, reply address and approved destination before enabling live SMTP. Use operating-system or service secrets for credentials.

- Gmail supports app passwords for eligible accounts. Configure SMTP at `smtp.gmail.com:465` and IMAP at `imap.gmail.com:993` when your provider policy permits it. Managed Workspace policies may require OAuth. [Gmail protocol settings](https://developers.google.com/workspace/gmail/imap/imap-smtp) · [Google app-password eligibility](https://support.google.com/accounts/answer/185833)
- Use your organization's approved OAuth-connected workflow for Exchange Online IMAP. Microsoft Entra OAuth for IMAP and SMTP requires tenant and mailbox configuration. Records Hawk accepts SMTP and IMAP credentials such as app passwords where permitted today. [Exchange Online modern authentication](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth)
- Once mail is configured, check the connection, then run `hawk worker --json` to view the number of messages matched or sent to review. Resolved transport outcomes are visible on the case. [Records Hawk mail variables](../README.md#mail-configuration)

### Check SMTP or IMAP without sending mail

```sh
hawk mail-check --json
hawk mail-check --connect --transport smtp
hawk mail-check --connect --transport imap
```

The first command checks the environment without opening sockets or creating a case database. With `--connect`, SMTP tests TLS and login only, and IMAP opens the configured mailbox read-only. SMTP credentials can be checked in sandbox mode. Keep `RH_MAIL_MODE=sandbox` until you are ready to approve actual requests. A passing connection check confirms access to the configured service. Use a separate approved test to confirm delivery and reply matching with a mailbox you control.

### Recover oversized IMAP replies

When a message exceeds the original email limit, Records Hawk lists it in **Inbox → Oversized emails to recover** and continues with later messages. The original stays in the provider mailbox. Use the subject or Message-ID to locate it, export the original `.eml` from your mail client, and import it in the Inbox. Raise `RH_MAX_ATTACHMENT_MB` and restart the server or worker if the file still exceeds the configured limit. Mark the notice handled when recovery is complete.

## Use the local EML mail drop

Give the mail workflow a private folder on the same machine, or a mounted location your Records Hawk process can access. Publish one complete RFC 5322 message per file. Use an intermediate `.part` name in the same directory and rename the finished file to a unique `.eml` name. The worker ignores staging files.

```sh
hawk --data-dir ./instance worker --no-imap --mail-drop /path/to/agency-mail --json
```

Set `RH_MAIL_DROP_DIR` for a scheduled worker to pick up the same folder without the command-line flag. Remove `--no-imap` to use both sources. The worker moves imported files and duplicates to `processed/`, and empty or oversized files to `rejected/`. It leaves files in place if a transient import or file move fails. Set a retention policy for these archive folders. The original message and attachment hashes stay in the case evidence store.

For a no-network check from the repository root, copy the fixture into a new mail drop, then process it in a separate local data directory.

```sh
mkdir -p ./instance-demo/mail-drop
cp samples/unmatched-agency-reply.eml ./instance-demo/mail-drop/reply.part
mv ./instance-demo/mail-drop/reply.part ./instance-demo/mail-drop/reply.eml
hawk --data-dir ./instance-demo worker --no-imap --mail-drop ./instance-demo/mail-drop --json
```

The sample goes to Inbox → Needs linking. If the worker processes the same original again, Records Hawk recognizes it as a duplicate.

## Gmail and n8n recipe

1. Watch a dedicated Gmail label or mailbox with an authorized workflow connection.
2. Fetch the matching Gmail message using `users.messages.get` with `format=raw`. Decode the returned base64url `raw` field to bytes. Preserve its original headers and MIME structure. [Gmail message retrieval](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get) · [Gmail raw message format](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages#Message)
3. In self-hosted n8n, write the binary bytes to a staging path on the mounted mail drop. Publish the finished file by renaming it on the same filesystem. Run the Records Hawk worker on the same schedule or after the export. [n8n local file node](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.readwritefile/)

## Microsoft 365 and Power Automate recipe

1. Use the Office 365 Outlook trigger for a dedicated mailbox or folder. Use its message ID in **Export email (V2)**. For a shared mailbox, use the matching mailbox-aware trigger and export settings. [Microsoft Outlook connector actions and triggers](https://learn.microsoft.com/en-us/connectors/office365/#export-email-v2)
2. Save the binary output to a private staging location. If the flow runs in the cloud, use an approved local sync or gateway and publish only fully transferred files into the drop.
3. Run `hawk worker --mail-drop /path/to/agency-mail --no-imap --json`. Review the case link and any suggested facts in the Inbox. For signed mail, confirm the exported attachments against Outlook before relying on them. [Microsoft Outlook connector limitations](https://learn.microsoft.com/en-us/connectors/office365/#known-issues-and-limitations)

The repository includes the file-drop connector and proves it with synthetic original mail. The provider recipes require you to configure a connection you control. Keep the sandbox outbox for local tests and send live mail from the confirmed SMTP screen or an approved mail client.

## Run a small filing pilot

1. Run `hawk sample` to check the complete synthetic case from draft to verified export. For a file-drop integration, also run the example above with `--no-imap`.
2. Use a dedicated mailbox or folder. Run the no-send connection checks for the transports you configured. For a controlled delivery check, use only a test recipient and mailbox you are authorized to use.
3. Select a small set of real records requests you already intend to file. Confirm each agency's intake and receipt rule, then use the approved email or portal workflow. Check your first acknowledgments manually against the raw message, the assigned case, and the effective receipt date.
4. Review the inbox and any oversized-mail notices each working day. At the end of the pilot, run `hawk pilot-report --since YYYY-MM-DD --json`. Use the report for filing and linking coverage, and verify a sample of the actual case matches and released records yourself.
