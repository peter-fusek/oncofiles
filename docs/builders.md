# Oncofiles for builders

Updated 2026-12-13

Oncofiles keeps the health records of you and your family: the documents in your own Google Drive and the values read from them, each with the document and page it came from. If you want to build your own tool on top, for example an overview in Claude or a script, you connect through the MCP server. This page describes only what works today.

## The MCP address

- `https://oncofiles.com/mcp` (Oncofiles, English)
- `https://zdravomat.sk/mcp` (Zdravomat, Slovak)

It is the same server with the same data and tools. The transport is streamable HTTP. The connector offers 83 tools ([tool reference](https://github.com/peter-fusek/oncofiles/blob/main/docs/mcp-reference.md)); maintenance tools are not on it. Without sign-in the server answers only `tools/list`, so you can see the tool list before you connect.

## Signing in

- **Claude.ai and ChatGPT:** OAuth. Add a custom connector with the address above and sign in with the Google account that is the patient's caregiver. A consent page shows which app is asking, where it sends you back and which account you are signed in with. Only known return addresses are accepted (claude.ai, claude.com, chatgpt.com, chat.openai.com).
- **Claude Code and other apps on your computer:** OAuth with a return to a local address on your computer. Command: `claude mcp add --transport http oncofiles https://oncofiles.com/mcp`, then `/mcp` in Claude Code and sign in in the browser.
- **Clients without OAuth:** a patient access token. Create it in the [dashboard](https://oncofiles.com/dashboard) under "Connect AI" and send it as `Authorization: Bearer <token>`. One token gives access to one patient. Treat it like a password; if it leaks, write to us and we revoke it.
- **Read-only access:** a person the caregiver gave read-only access and allowed their own AI connector can call only the tools marked `viewer`.

What your assistant reads goes to its provider (for example Anthropic or OpenAI) under your account there. When you share something you built, share its code, never results pasted into it.

## What you read

- **A stable id per value.** Every value has a stable id, a UUID (`id` in `dashboard_feed`, `fact_id` in `source_ref`). It stays the same when the document is read again; a correction keeps it and raises `version_id`. Store this id, not a row number.
- **Verification state.** `verification` is `machine` (checked by machine against the text of its page), `unverified`, `verified` (a person confirmed it) or `corrected` (a person corrected it). More states may be added, so always show `verification_label` next to the value. An entry an assistant made is labelled "entered by the assistant, not verified".
- **Source reference.** `source_ref` on values and documents: `document_id`, `fact_id`, `page`, `evidence` (the printed text), `label`, `date` with `date_kind` and `date_precision`, `verification`, `drive_url` (the original in the patient's Google Drive) and `dashboard_url` (the document in Oncofiles). Show `drive_url` as "View original" and `dashboard_url` as "Open in Oncofiles".
- **All values in pages.** `dashboard_feed` returns at most 1000 values per page (`limit` up to 2000); a page also ends near 140 kB. Repeat with `cursor` = `next_cursor` until it is `null`; `since` returns only newer values. A value printed twice comes once; the hidden ones are in `duplicates`. A reference range is always one a lab printed (`ref_source`).
- **Document text.** `document_text` returns the stored text of a page, so you can check a value.

## Limits

- at most 120 tool calls per minute per token or sign-in,
- at most 4 requests at once per signed-in account,
- at most 500 documents per patient,
- new documents are read on our server first, which takes a few minutes per page; the dashboard shows what is still in progress,
- Claude.ai keeps its own copy of the tool list; after a change, refresh it under Settings → Connectors → Oncofiles → `…` → Refresh tools list.

## What an agent may never complete

These actions change who can reach the records, or remove them. No tool on the connector completes them:

| Action | Who completes it |
| --- | --- |
| Create an access token for a client without sign-in | a person, signed in, in the dashboard |
| Revoke an access token | the maintainer, on the person's request |
| Create or revoke a device import key | a person, signed in, in the dashboard |
| Invite someone, change or end their access, or accept an invitation | a person, signed in, in the dashboard |
| Create, renew or revoke a read-only link | a person, signed in, in the dashboard |
| Connect a Google Drive folder | a person, signed in, in the dashboard |
| Disconnect Google Drive | a person, signed in, in the dashboard |
| Erase a patient's data | the maintainer, on the person's request |
| Confirm or correct a record an assistant entered | nobody yet: the record stays marked as entered by the assistant, not verified |

Tools that write say `read-only: no` in the reference, and most clients ask before running them. An entry an assistant adds stays unverified.

## When Oncofiles is not the right choice

- **You need results interpreted.** Oncofiles does not diagnose, does not propose treatment and does not interpret results. It returns values as printed, with their source.
- **You need a medical device.** Oncofiles is not a medical device and does not replace a doctor.
- **Your app works over other people's records.** Oncofiles is for your own records and your family's, accessed by their caregiver. It is not for clinics, clinical trials or services that collect patients.
- **You need a REST API.** The interface is MCP; there is no public REST API.

## Links

- [Tool reference (generated from the code)](https://github.com/peter-fusek/oncofiles/blob/main/docs/mcp-reference.md)
- [Connecting an AI assistant](https://github.com/peter-fusek/oncofiles/blob/main/docs/connectors.md)
- [Source code (MIT)](https://github.com/peter-fusek/oncofiles)
