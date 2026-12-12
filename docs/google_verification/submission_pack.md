# Google OAuth data-access verification: submission pack (#1319)

Part of #413 and the Gmail + Calendar epic #1315. Prepared 2026-12-12 from `main`
(after #1316 Gmail label import and #1317 Calendar import were merged).

This pack holds everything the maintainer needs to fill in the Google Cloud
Console verification form, except what only he can do: record and upload the
demo video, press "Submit", pick and pay the CASA assessor. The GCP project, its
OAuth client and the test accounts are named only in the private RUNBOOK.

Sources quoted below were read on 2026-12-12. Google changes these pages; re-check
the linked page before submitting.

| Topic | Source |
|---|---|
| Restricted scope verification (security assessment, yearly revalidation, demo video, justification) | <https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification> |
| Sensitive scope verification (brand verification first, demo video rules) | <https://developers.google.com/identity/protocols/oauth2/production-readiness/sensitive-scope-verification> |
| List of restricted scopes | <https://support.google.com/cloud/answer/13464325> |
| Security assessment (CASA, assurance levels, Letter of Validation) | <https://support.google.com/cloud/answer/13465431> |
| Requesting minimum scopes | <https://support.google.com/cloud/answer/13807380> |
| Google API Services User Data Policy (incl. Limited Use) | <https://developers.google.com/terms/api-services-user-data-policy> |
| Workspace API User Data and Developer Policy (AI/ML clause, in-product disclosure) | <https://developers.google.com/workspace/workspace-api-user-data-developer-policy> |
| Calendar API scopes | <https://developers.google.com/workspace/calendar/api/auth> |
| CASA (App Defense Alliance) and its authorized labs | <https://www.appdefensealliance.org/standards/casa>, <https://www.appdefensealliance.org/certification/authorized-labs> |

---

## 1. Scopes the code requests today

All Google consent URLs are built in `src/oncofiles/oauth.py`. Every URL asks for
`access_type=offline`, `prompt=select_account consent`; the per-service URL also
sets `include_granted_scopes=true` (incremental authorization).

### 1.1 Scope constants (`oauth.py`)

| Constant | Scope | Google classification |
|---|---|---|
| `SCOPE_DRIVE` / `SCOPES` | `https://www.googleapis.com/auth/drive` | **Restricted** (Drive list in support answer 13464325) |
| `SCOPE_GMAIL` | `https://www.googleapis.com/auth/gmail.readonly` | **Restricted** (Gmail list in support answer 13464325) |
| `SCOPE_CALENDAR` | `https://www.googleapis.com/auth/calendar.readonly` | **Sensitive** (not on the restricted list; Google's sensitive-scope page uses "read events stored in Google Calendar" as its example of a sensitive scope). Confirm on the console's Data Access page, which shows the classification of every configured scope. |
| `IDENTITY_SCOPES` | `openid`, `https://www.googleapis.com/auth/userinfo.email` | Non-sensitive |

The dashboard sign-in (Google Identity Services button, verified locally by
`google_id_token.verify`, #530) receives an ID token only (e-mail, name); it is
not an OAuth scope request against an API.

### 1.2 Per flow

| Flow (entry point) | Scopes in the consent URL | Gate |
|---|---|---|
| Wizard step 2 "Authorize Google Drive" → `GET /oauth/authorize/drive` (`dashboard.js` `wizardStep2Auth`) | `drive` + identity | #852 onboarding gate on a first link; caregiver/admin ACL (#867) |
| MCP tool `gdrive_auth_url` → `oauth.get_auth_url` | `drive` + identity (no `include_granted_scopes`) | ACL via `_resolve_patient_id`; onboarding gate |
| Dashboard "Data sources" card, Gmail → `GET /oauth/authorize/gmail` (`GMAIL_SCOPES`) | `drive` + `gmail.readonly` + identity | `GMAIL_CALENDAR_ENABLED`; consent step in the card first (`SOURCE_CONSENT_TEXT`) |
| Dashboard "Data sources" card, Calendar → `GET /oauth/authorize/calendar` (`CALENDAR_SCOPES`) | `drive` + `calendar.readonly` + identity | same |
| `GET /oauth/authorize/all` (`ALL_SCOPES`) | `drive` + `gmail.readonly` + `calendar.readonly` + identity | same; no dashboard caller today |
| MCP tools `gmail_auth_enable` / `calendar_auth_enable` (`tools/integrations.py`) | as the Gmail / Calendar rows | same |

`oauth.allowed_scopes()` is the single chokepoint: while `GMAIL_CALENDAR_ENABLED`
is off (production default) it strips `gmail.readonly` and `calendar.readonly`
from every URL, so today production only ever asks for `drive` + identity.
**The Data Access page of the consent screen must list exactly `drive`,
`gmail.readonly`, `calendar.readonly` (+ the non-sensitive identity scopes)
before submission**, and the flag must be on (at least for the test account) to
record the video.

### 1.3 API methods actually called

| Scope | Methods (file) | Writes? |
|---|---|---|
| `drive` | `files.list/get/get_media/export`, `files.create` (upload, folder), `files.update` (rename, move, text sidecars `.md/.json/.jsonl/.txt` only), `files.update(trashed)` only for an empty folder or the run canary, thumbnails (`gdrive_client.py`, `curated/drive_ops.py`) | Yes, inside the connected folder only (curated contract, #562). Originals are never deleted, trashed or overwritten (`tests/test_curated_originals_invariant.py`); no `files.delete` anywhere. |
| `gmail.readonly` | `users.labels.list` (USER labels only), `users.getProfile` (historyId), `users.messages.list` with `labelIds=[chosen label]`, `users.history.list` with `labelId`, `users.messages.get` as a partial response (`MESSAGE_PARTS_FIELDS`: labels, date, top-level headers, MIME tree; never the body), `users.messages.attachments.get` (`gmail_client.py`, `gmail_import.py`) | No |
| `calendar.readonly` | `calendarList.list`, `events.list` with syncToken per chosen calendar (`calendar_client.py`, `calendar_import.py`) | No |

---

## 2. Per-scope justifications (paste into the form)

Each text is under 1000 characters. Section anchors refer to `/privacy`
(English) and `/sk/privacy` (Slovak), which share the same ids.

### 2.1 `https://www.googleapis.com/auth/drive` (restricted)

> Oncofiles organises a patient's medical documents (reports, lab results, scans) in ONE Google Drive folder the user picks in our dashboard. In that folder it reads each file, recognises its text on our own server with a local model, renames it to a standard name, sorts it into subfolders and writes a text transcript next to it. Users add files themselves (phone scans, Drive uploads, shared folders), so we must read files our app did not create: drive.file only covers files the app created or the user opened with the app, so new scans would stay invisible; drive.readonly cannot rename, move or write transcripts. We never delete or overwrite an original and never touch files outside the chosen folder. Data is processed on our server in the EU, never sold, never used for ads or to train AI models, and goes to the user's own AI assistant (Claude, ChatGPT) only when the user asks it. Privacy policy sections 1 and 9.

(924 characters.) **Risk:** reviewers routinely propose `drive.file` +
Google Picker for single-folder apps. See open item O1 (#705) before submitting.

### 2.2 `https://www.googleapis.com/auth/gmail.readonly` (restricted)

> Users can bring medical documents that arrive by e-mail (lab results, discharge reports from clinics) into their Oncofiles folder. In our dashboard the user picks ONE Gmail label (for example "Health"; a Gmail filter can apply it). We list only user labels, then read only messages carrying that label, and from each message only its attachments (PDF, images, text notes). The message body is never downloaded or stored; we keep only the message id, date, a keyed hash of the sender and which files were filed. Attachments go to the user's own Drive folder and are read by a local model on our server, like any other document. gmail.metadata cannot download attachments and gmail.labels cannot read messages, so gmail.readonly is the narrowest scope that works. No sending, deleting or modifying mail. Data is never sold, never used for ads or AI training, and reaches the user's AI assistant only at the user's request.

(920 characters.)

### 2.3 `https://www.googleapis.com/auth/calendar.readonly` (sensitive)

> Users see their doctor visits on the patient timeline next to their documents, and the assistant can answer "when is my next visit?". In our dashboard the user chooses which calendars to read; nothing is read without that choice. From events the user organised or accepted we store only the title, place and start/end time as a visit, marked "from calendar, not verified"; descriptions, attendees and organisers are never stored. Unanswered or declined invitations are ignored. We need to list the user's calendars (so they can choose) and read events of the chosen ones incrementally with sync tokens; the app never creates, changes or deletes events. Processing runs on our server in the EU, never by a cloud AI model; data is never sold, never used for ads or AI training, and reaches the user's AI assistant only when the user asks.

(836 characters.) **Note:** Google will ask why `calendar.calendarlist.readonly`
+ `calendar.events.readonly` are not enough; today they probably would be. See
open item O2.

---

## 3. Mismatches between code, privacy text and justification (TODO for Peter)

| # | Mismatch | Where | Proposed fix |
|---|---|---|---|
| M1 | `/privacy#access` and `/sk/privacy#access` say "Gmail and Google Calendar — not used at the moment". The code ships both (#1316, #1317) behind `GMAIL_CALENDAR_ENABLED`, and the dashboard already shows the consent step. | `server.py` privacy body, `legal_sk.py` line ~38 | #1318: privacy section on Gmail + Calendar (what is read, what is stored, retention, Limited Use, no training), `CONSENT_VERSION` bump, both languages. **Must be live before submission** (the reviewer reads the policy). |
| M2 | The landing block `#google-data` says "Gmail and Google Calendar: not used at the moment". | `landing.html` | Update together with M1 (#1318 scope). |
| M3 | `/privacy` has no explicit "Google user data is not used to train AI/ML models" sentence. The landing (`#google-data`) and the dashboard consent texts have it; the Workspace policy requires it for Workspace data. | `/privacy#processing`, `#google-api` | Add one sentence in `#processing` or `#google-api`, both languages. |
| M4 | `/privacy#audit`: "Administrators of the service can open any patient's records, for operation and support." Limited Use allows humans to read Google user data only with the user's affirmative agreement for specific data, for security, for legal compliance, or aggregated for internal operations. "Support" is not on that list. | `/privacy#audit`, admin read path (#868 audit) | Narrow the sentence to the allowed cases (security / abuse investigation, legal, or at the user's request for a specific document), and keep the #868 `patient_read` audit as the evidence. Decision O4. |
| M5 | `/privacy#storage` lists "the Google access token for Drive" only; with Gmail/Calendar the same token holds those grants, and `email_entries` / calendar `encounters` are new stored data. | `/privacy#storage`, `#retention`, `#rights` | Name the stored Gmail/Calendar metadata, its retention and that the export / erasure cover them (`data_rights.REGISTRY` already does). |
| M6 | `/privacy#rights`: the "disconnect Google Drive" button is described; disconnecting Gmail / Calendar today means "choose nothing" in the Data sources card (reading stops, token kept). | `dashboard.js` sources card, `/privacy#rights` | Either document "stop" + Google Account permissions for revoking, or add a real per-source revoke (#1318). |
| M7 | Old `email_entries` rows from the retired cloud `gmail_sync` path may still hold subject / body / addresses, while the justification says the body is never stored. | DB (production) | Infra check: count rows with non-empty subject/body; if any, decide (O6). |
| M8 | #413 body names the GCP project id in a public issue. Not a verification blocker, just hygiene against the "no IDs in the public repo" rule. | GitHub #413 | Edit the issue text (optional). |

No mismatch found between the Drive justification and `/privacy#access` (both
say: whole Drive requested, only the chosen folder used, nothing permanently
deleted, narrower scope would miss user-added files), nor with the wizard step 2
text in `dashboard.html`.

---

## 4. Google API Services User Data Policy / Limited Use checklist

| Requirement (policy) | Oncofiles compliance | Status |
|---|---|---|
| Privacy policy fully documents the app's handling of Google user data, linked in the OAuth client | `/privacy` + `/sk/privacy`: `#access`, `#processing`, `#storage`, `#sharing`, `#google-api` | Gaps for Gmail and Calendar (see the mismatch table) |
| Limited Use affirmative statement | `/privacy#google-api` (§9) and landing `#google-data` (`.limited-use`): "adheres to the Google API Services User Data Policy, including the Limited Use requirements" | OK |
| Accurate representation, honest purpose | Landing `#google-data`, the wizard Drive step text, Data sources consent texts | OK once the Gmail and Calendar lines are fixed |
| Minimum scopes, requested in context (incremental) | Drive at patient creation; Gmail/Calendar only from the Data sources card with `include_granted_scopes=true`; `allowed_scopes` gate | OK; open O1 (Drive), O2 (Calendar) |
| Use only for user-facing features | Drive: document organising + extraction; Gmail: attachments of one label into the folder; Calendar: visits on the timeline / chat "next visit" | OK |
| Transfer only to provide user-facing features with consent | Only to the user's own AI assistant when the user asks (`/privacy#processing`, `#sharing`); read-only viewers' own AI only when the caregiver allows it (`#read-only-access`, #1217) | OK |
| No transfer/sale to ad platforms, data brokers; no ads; no credit decisions | `/privacy#processing` "no advertising, profiling"; §5 "We do not sell, share, or transfer"; GA only on public pages, never in the app (#700) | OK |
| No AI/ML model training beyond the user's own personalized model (Workspace policy) | Local model only, inference only (`cloud_guard.local_only`, #925); no training pipeline exists | OK in code; text gap M3 |
| No human reading except consent / security / legal / aggregated internal ops | Admin access exists (`DASHBOARD_ADMIN_EMAILS`), audited (#868 `patient_read`); logs carry ids/codes only (`app_log.RedactFilter`, #706) | Gap M4 |
| Secure in transit and at rest | TLS via Traefik + Let's Encrypt; encrypted disk; AES-GCM for held files / chat / quarantine; OAuth tokens stored server-side, MCP tokens as SHA-256 digests | OK |
| Secure handling, least access in code | Per-patient token use only (`_create_patient_clients`), ACL helpers (#867), patient-id guard (#791), curated write block (#562), no `files.delete` (AST lock) | OK |
| In-product disclosure immediately before consent, affirmative action, not only in the policy (Workspace policy, web: separate dialog) | Drive: wizard step 2 text + button "Authorize Google Drive"; Gmail/Calendar: consent step in the Data sources card (`SOURCE_CONSENT_TEXT`, `SOURCE_CONSENT_GOOGLE`) + button | Mostly OK; check that the step is a distinct panel with an explicit confirm button (it is a card step, not a modal dialog) |
| Help content on managing / deleting data | `/privacy#rights`: export ZIP, Drive disconnect, deletion on request within 30 days | Gap M6 for Gmail/Calendar |
| User can revoke | Google Account permissions link in wizard and `/privacy#access`; `POST /api/drive-disconnect` revokes at Google when unshared (#856) | OK for Drive; M6 |
| Security assessment for restricted scopes, yearly | Not done yet | Section 6 |

---

## 5. Demo video script (target 3:30, hard limit 4:00)

Rules from Google: upload to YouTube as **Unlisted**, English UI, show the full
grant flow, the app name on the consent screen, **the OAuth client ID in the
browser address bar**, and how each scope's data is used.

Setup (before recording): a separate Chrome profile signed in to the sandbox
Google account (non-admin caregiver of the sandbox patient, synthetic documents
only, dated 2027+); `GMAIL_CALENDAR_ENABLED=true` on the instance being recorded;
dashboard language EN; a Gmail label "Health" holding one synthetic lab PDF; a
calendar "Doctor visits" holding one accepted synthetic visit; an empty Drive
folder plus one synthetic scan uploaded to it by hand. Hide bookmarks, close
other tabs, zoom the browser to 125 %. No real names, no admin account (the
admin zone must not appear).

| Time | Shot | Narration / on-screen caption |
|---|---|---|
| 0:00–0:15 | `oncofiles.com` landing, scroll to "How Oncofiles uses your Google data" | What the app does; Google data is processed locally, Limited Use statement |
| 0:15–0:35 | Sign in to `/dashboard` with Google (account picker) | Sign-in gives only e-mail and name |
| 0:35–0:55 | New patient wizard: create the synthetic patient, step 2 text visible | Read the disclosure: whole Drive requested, only the chosen folder used, nothing deleted |
| 0:55–1:25 | Click "Authorize Google Drive". **Pause on the Google URL: zoom on `client_id=` in the address bar.** Account picker, consent screen showing the app name and the Drive permission, "Continue" | Consent for `drive` |
| 1:25–1:55 | Pick the folder in the wizard folder picker; the curated bootstrap runs; the hand-uploaded scan appears in the inbox row, then (time cut) filed with a standard name, its transcript `.md` beside it in Drive | Why `drive`: a file the user added by hand is read, renamed, sorted, transcribed; originals kept |
| 1:55–2:25 | Dashboard "Data sources" card → Gmail → consent step text → "Continue" → Google consent with `client_id` in the URL and the Gmail permission → back in the card, **label picker (#1316)**: choose "Health" | Only one label is read; body never stored |
| 2:25–2:45 | (time cut) the labelled mail's PDF arrives as a document row; open it: values with source page | Attachment filed into the Drive folder and read locally |
| 2:45–3:10 | Data sources → Calendar → consent step → Google consent (`client_id` visible, calendar permission) → choose "Doctor visits"; the visit appears on the timeline marked "from calendar, not verified" | Only chosen calendars, title/place/time only |
| 3:10–3:25 | Claude.ai with the Oncofiles connector: "When is my next visit and what was my last lab value?" Answer with citations | Transfer to the user's own AI assistant only when asked |
| 3:25–3:45 | Data sources: stop Gmail (choose no label); patient settings: "Disconnect Google Drive" (armed second click); then `myaccount.google.com/permissions` showing the app can be removed | Revoke / disconnect |
| 3:45–3:55 | `/privacy#google-api` | Limited Use statement |

Recording tips: record at 1080p, cut the waiting times, keep each consent screen
on screen for at least 3 seconds, no music needed. Upload title: "Oncofiles —
Google OAuth scope demonstration (drive, gmail.readonly, calendar.readonly)".

---

## 6. CASA security assessment

**Which tier.** Google asks for a security assessment for apps that access
restricted data (Drive, Gmail) through a third-party server, revalidated every
year (restricted-scope page; support answer 13465431). Google now names the
levels AL1 / AL2 (older lab material calls them Tier two and Tier three) and assigns them
"risk-based" by user count, requested scopes and other signals; Google's Trust &
Safety team tells the developer which level applies when it is time to start.
For a new app under 100 users with read-only Gmail and Drive, the usual outcome
reported by labs is the lower level (AL1 / "Tier 2": a self-run scan validated
by a lab, plus a questionnaire). Do not pay before Google names the level.

**Authorized labs** (App Defense Alliance list, 2026-12-12): Bishop Fox, DEKRA,
Eydle, Leviathan Security Group, NCC Group, NetSentries, NowSecure (mobile
only), Prescient Security, TAC Security, ValueMentor.

**Costs.** Neither Google nor the App Defense Alliance publishes prices; the
developer pays the lab. Third-party figures (unverified, partly dated 2024,
<https://www.switchlabs.dev/post/casa-tier-2-tier-3-security-review-providers-pricing-and-the-cheapest-option>):
TAC Security Tier 2 about USD 540 (basic) to USD 720–900 (premium, more
rescans), Tier 3 about USD 4,500; other labs about USD 800–1,500 for Tier 2 and
USD 5,000–8,000 for Tier 3. Confirm the current price with the lab.

**Rough steps.**
1. Brand verification passes (#1319 item 1).
2. Submit data-access verification (the justifications and the video link from this pack).
3. Google reviews scopes and policy; answer follow-ups at the project's support / developer contact address.
4. Google Trust & Safety starts the assessment and names the level.
5. Register with the chosen lab; for the lower level: run the lab's / CASA-approved DAST scan against `oncofiles.com` (and SAST if the lab asks), fix findings, fill in the CASA questionnaire, the lab validates and issues the Letter of Validation to Google.
6. Approval; the 100-user cap is lifted; update the landing, FAQ, wizard Drive step and `/privacy#access` text about the unverified warning.
7. Calendar reminder: revalidation every 12 months.

**Material for the questionnaire**: `CLAUDE.md` security bullets (rate limiting
#591, CSP pinning, cookie session #529, HMAC key derivation #502, OAuth consent
and redirect allowlist #898, hidden operator surface #887, no automatic deletion
#734, encryption of held data, audit logs #868), the external pentest of
2026-11-27 and its fixes (#1027), and the RUNBOOK security section (private).

---

## 7. Open items needing Peter's decision

- **O1 — Drive scope (#705).** Submit with full `drive` (current text, risk of a
  "use drive.file + Picker" rejection) or first evaluate `drive.file` + Picker.
  Recommendation: submit with `drive` and the justification above (user-added
  files are the core of the product), but have #705's answer ready if asked.
- **O2 — Calendar scope.** The code calls only `calendarList.list` and
  `events.list`; `calendar.calendarlist.readonly` + `calendar.events.readonly`
  look sufficient and are narrower than `calendar.readonly`. Switch before
  submission (small code change in `oauth.py` + `required_scopes`, existing
  grants would need re-consent) or justify `calendar.readonly`.
  Recommendation: switch, verify the classification on the Data Access page.
- **O3 — One submission or two.** Submit Drive alone now (Gmail/Calendar still
  off in production) or all three together after #1318 and the staged
  production run. #1315 says together; that delays Drive.
- **O4 — Admin access wording (M4).** Decide the allowed reasons for an admin to
  open a patient and update `/privacy#audit` (both languages, `CONSENT_VERSION`).
- **O5 — Video environment.** Record on production with the flag on for the
  sandbox patient only, or on a staging route / test OAuth client as #1319
  suggests (the client ID in the video must be the one under review).
- **O6 — Legacy `email_entries` contents (M7).** If old rows hold subject/body,
  clear them (needs a #734 decision: it is a user-data change) or keep and
  disclose.
- **O7 — CASA lab and budget.** Pick the lab after Google names the level.
- **O8 — In-product disclosure form.** Is the Data sources card's consent step
  enough, or should it become a modal dialog (the Workspace policy says a
  separate dialog for web products)?
