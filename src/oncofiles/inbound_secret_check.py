"""Check the dedicated inbound / consent secrets before a bearer rotation (#1221).

Run inside the app container (the env is the production env):

    python -m oncofiles.inbound_secret_check
    printf %s "$CANDIDATE" | python -m oncofiles.inbound_secret_check --candidate-stdin

Prints one JSON object: booleans and short key FINGERPRINTS
(``secrets_keys.key_fingerprint``: the first 12 hex chars of
``HMAC(key, "oncofiles.key_fingerprint.v1")``). Never a key, a secret, a token
or the bearer. No DB, no network, no file written.

Fields: ``inbound_address_secret_set`` / ``_pinned`` / ``mcp_consent_secret_set``;
``effective_fingerprint`` (the address key in use), ``derived_fingerprint``
(the key the current ``MCP_BEARER_TOKEN`` derives, null without a bearer),
``matches_derived``; with ``--candidate-stdin`` also ``candidate_valid``,
``candidate_pinned``, ``candidate_fingerprint`` and ``candidate_matches_derived``
(the value read from stdin, one trailing newline stripped).

Safe to rotate the bearer only when ``inbound_address_secret_set`` is true and
``effective_fingerprint`` equals the fingerprint recorded before the change.
"""

from __future__ import annotations

import argparse
import json
import sys

from oncofiles import secrets_keys


def report(candidate: str | None = None, bearer: str | None = None) -> dict:
    out: dict = {
        "inbound_address_secret_set": secrets_keys.inbound_address_override_set(),
        "inbound_address_secret_pinned": secrets_keys.inbound_address_override_pinned(),
        "mcp_consent_secret_set": secrets_keys.mcp_consent_override_set(),
    }
    try:
        derived: bytes | None = secrets_keys.derived_inbound_address_key(bearer)
    except RuntimeError:
        derived = None
    out["derived_fingerprint"] = secrets_keys.key_fingerprint(derived) if derived else None
    try:
        effective: bytes | None = secrets_keys.inbound_address_key(bearer)
        out["effective_valid"] = True
    except secrets_keys.PinnedKeyFormatError:
        effective, out["effective_valid"] = None, False
    except RuntimeError:
        effective, out["effective_valid"] = None, True  # nothing to derive from
    out["effective_fingerprint"] = secrets_keys.key_fingerprint(effective) if effective else None
    out["matches_derived"] = bool(effective and derived and effective == derived)
    if candidate is not None:
        try:
            key: bytes | None = secrets_keys.override_key_bytes(candidate) if candidate else None
            out["candidate_valid"] = key is not None
        except secrets_keys.PinnedKeyFormatError:
            key, out["candidate_valid"] = None, False
        out["candidate_pinned"] = candidate.startswith(secrets_keys.PINNED_KEY_PREFIX)
        out["candidate_fingerprint"] = secrets_keys.key_fingerprint(key) if key else None
        out["candidate_matches_derived"] = bool(key and derived and key == derived)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oncofiles.inbound_secret_check")
    parser.add_argument(
        "--candidate-stdin",
        action="store_true",
        help="also check a candidate INBOUND_ADDRESS_SECRET value read from stdin",
    )
    args = parser.parse_args(argv)
    candidate = None
    if args.candidate_stdin:
        candidate = sys.stdin.read()
        if candidate.endswith("\n"):
            candidate = candidate[:-1]
    print(json.dumps(report(candidate), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
