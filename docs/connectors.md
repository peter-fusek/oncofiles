# Connecting an AI client to Oncofiles

Oncofiles is a remote MCP server at:

```
https://oncofiles.com/mcp
```

The Slovak edition, Zdravomat, is the same server at `https://zdravomat.sk/mcp` ([guide in Slovak](connectors-sk.md)).

Each client signs in with the Google account that is the patient's caregiver in Oncofiles. The connector shows only the user tools: reading documents, lab values, timelines, and your own corrections. Maintenance tools (re-runs, re-OCR, backfills) are not part of the connector.

## How sign-in works (all clients)

1. The client opens Oncofiles' sign-in page.
2. If you are not signed in to the Oncofiles dashboard, you sign in with Google first. Then you return to the same page.
3. A consent page shows which app is asking, where it will send you back, and which account you are signed in with. Check that the app is the one you are adding, then allow it.

Only known callbacks are accepted: Claude (claude.ai, claude.com), ChatGPT (chatgpt.com, chat.openai.com) and apps on your own computer (Claude Code, Claude Desktop). An app that names itself after Claude, ChatGPT or Oncofiles but sends you back somewhere else is refused.

## Claude.ai

1. Go to **Settings → Connectors → Add custom connector**.
2. Name: `Oncofiles`. URL: `https://oncofiles.com/mcp`.
3. Click **Connect** and sign in as described above.

### After an update: refresh the tools list

Claude.ai keeps its own copy of a connector's tool list. After Oncofiles adds or renames tools, that copy can be out of date. A tool then exists but Claude cannot call it.

To fix it, go to **Settings → Connectors → Oncofiles → `…` → Refresh tools list**. A toast confirms "Tools list refreshed". You do not need to disconnect and reconnect.

## ChatGPT

Coming soon: this connection has not been re-verified on the current server yet, so we do not list it as working. The planned steps:

1. Turn on Developer mode under **Settings → Apps & Connectors → Advanced settings**.
2. Create a connector with the URL `https://oncofiles.com/mcp` and OAuth authentication.
3. Sign in as described above.

## Claude Code

```bash
claude mcp add --transport http oncofiles https://oncofiles.com/mcp
```

Then run `/mcp` inside Claude Code and choose Oncofiles to sign in. The browser sends you back to a local address on your computer, which is allowed.

## Claude Desktop

Claude Desktop uses the connectors of your Claude account. Add Oncofiles once, either in Claude.ai or in Desktop under **Settings → Connectors**, and it appears in both.

Developers who run their own copy locally (stdio) can use the config in the README instead ([Connect to Claude Desktop](../README.md#connect-to-claude-desktop)).

## Clients without OAuth

The dashboard can create a patient token on request (**Connect AI** dialog). It is meant for a client that only supports a bearer token. A token gives access to that one patient. Treat it like a password. These `onco_` tokens are legacy: they keep working, and where the **Apps and keys** panel is switched on you can see and revoke them there. The panel creates read-only builder keys (`ofk_live_…`) instead: one patient, at most 90 days, shown once, revocable at any time.

## Troubleshooting

- **A tool exists but Claude cannot call it.** Refresh the tools list (see above).
- **"Sign in required" or an authorization error.** Sign in to the dashboard at `https://oncofiles.com/dashboard`, then connect again. If an older connection keeps failing, remove the connector and add it again.
- **Wrong account or no patient visible.** You are signed in with an account that is not the patient's caregiver. Sign out, sign in with the caregiver account (for example `caregiver@example.test`), and connect again.
- **Answers lack recent documents.** New documents are read on the server first, which can take a few minutes per page. The dashboard shows which documents are still in progress.
