# Security policy

Oncofiles handles health records, so we take reports about its security seriously.

## How to report

Please report a suspected vulnerability privately, not in a public issue or pull request:

- **GitHub:** use "Report a vulnerability" on the repository's Security tab (private vulnerability reporting).
- **E-mail:** support@oncofiles.com

Describe what you found, where (URL, endpoint, file or tool name) and how to reproduce it. We will acknowledge your report **within 7 days** and keep you informed until it is resolved.

## What not to include

- **No real patient data.** Never send real medical documents, lab values, names, birth numbers or other personal data, yours or anyone else's. Use invented values.
- No credentials or tokens of real accounts.

## Scope

In scope: this repository's code and the services it runs at oncofiles.com and zdravomat.sk (the MCP server, the dashboard, the OAuth flow and the public pages).

Out of scope: third-party services we use (Google, the mail relay and the AI clients that connect to Oncofiles), denial-of-service and load testing, social engineering, and findings that need physical access to a device.

Please test only against your own account and your own data, and stop as soon as you see data that is not yours.
