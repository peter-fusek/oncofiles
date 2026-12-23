"""Check every bearer-derived key before a bearer rotation (#1221).

Run inside the app container (the env is the production env):

    python -m oncofiles.secret_check
    printf %s "$CANDIDATE" | python -m oncofiles.secret_check --candidate-stdin [--key NAME]

(``python -m oncofiles.inbound_secret_check`` is the same tool.)

Prints one JSON object: booleans and short key FINGERPRINTS
(``secrets_keys.key_fingerprint``: the first 12 hex chars of
``HMAC(key, "oncofiles.key_fingerprint.v1")``). Never a key, a secret, a token
or the bearer. No DB, no network, no file written.

``keys.<name>`` for every key of ``secrets_keys.BEARER_DERIVED_KEYS``:
``env``, ``stored``, ``set``, ``pinned`` (null where the env takes no ``hex:``
pin), ``valid``, ``effective_fingerprint`` (the key in use),
``derived_fingerprint`` (what the current ``MCP_BEARER_TOKEN`` derives, null
without a bearer) and ``matches_derived``. ``bearer_rotation_ready`` = every
env set. With ``--candidate-stdin`` (default key ``inbound_address``) also
``candidate_key``, ``candidate_valid``, ``candidate_pinned``,
``candidate_fingerprint`` and ``candidate_matches_derived`` (the value read
from stdin under that key's own rule, one trailing newline stripped). The
top-level ``inbound_address_*`` / ``effective_*`` / ``derived_fingerprint`` /
``matches_derived`` fields are the #1244 report of the address key.
``short_root_env_names`` lists the env names of root secrets
(``secrets_keys.ROOT_ENV_NAMES``) set but shorter than
``secrets_keys.ROOT_VALUE_MIN_CHARS``; ``root_values_long_enough`` = none.

Rotate the bearer only when ``bearer_rotation_ready`` is true and every stored
key's ``effective_fingerprint`` equals the one recorded before the change.
"""

from __future__ import annotations

import argparse
import json
import sys

from oncofiles import secrets_keys


def _fp(key: bytes | None) -> str | None:
    return secrets_keys.key_fingerprint(key) if key else None


def _derived(spec: secrets_keys.BearerDerivedKey, bearer: str | None) -> bytes | None:
    try:
        return spec.derived(bearer)
    except RuntimeError:
        return None


def key_report(spec: secrets_keys.BearerDerivedKey, bearer: str | None = None) -> dict:
    derived = _derived(spec, bearer)
    try:
        effective: bytes | None = spec.effective(bearer)
        valid = True
    except secrets_keys.PinnedKeyFormatError:
        effective, valid = None, False
    except RuntimeError:
        effective, valid = None, True  # nothing to derive from
    return {
        "env": spec.env,
        "stored": spec.stored,
        "set": spec.override_set(),
        "pinned": spec.pinned() if spec.pinnable else None,
        "valid": valid,
        "effective_fingerprint": _fp(effective),
        "derived_fingerprint": _fp(derived),
        "matches_derived": bool(effective and derived and effective == derived),
    }


def _root_report() -> dict:
    names = secrets_keys.short_root_env_names()
    return {"short_root_env_names": names, "root_values_long_enough": not names}


def report(
    candidate: str | None = None, bearer: str | None = None, key: str = "inbound_address"
) -> dict:
    keys = {spec.name: key_report(spec, bearer) for spec in secrets_keys.BEARER_DERIVED_KEYS}
    inbound = keys["inbound_address"]
    out: dict = {
        "keys": keys,
        "bearer_rotation_ready": all(k["set"] for k in keys.values()),
        # #1244 fields (the address key)
        "inbound_address_secret_set": inbound["set"],
        "inbound_address_secret_pinned": bool(inbound["pinned"]),
        "mcp_consent_secret_set": keys["mcp_consent"]["set"],
        "effective_valid": inbound["valid"],
        "effective_fingerprint": inbound["effective_fingerprint"],
        "derived_fingerprint": inbound["derived_fingerprint"],
        "matches_derived": inbound["matches_derived"],
        # #1618: env names of root secrets shorter than the minimum (never a value)
        **_root_report(),
    }
    if candidate is not None:
        spec = secrets_keys.BEARER_DERIVED_BY_NAME[key]
        derived = _derived(spec, bearer)
        try:
            cand: bytes | None = spec.value_bytes(candidate) if candidate else None
            out["candidate_valid"] = cand is not None
        except secrets_keys.PinnedKeyFormatError:
            cand, out["candidate_valid"] = None, False
        out["candidate_key"] = spec.name
        out["candidate_pinned"] = spec.pinnable and candidate.startswith(
            secrets_keys.PINNED_KEY_PREFIX
        )
        out["candidate_fingerprint"] = _fp(cand)
        out["candidate_matches_derived"] = bool(cand and derived and cand == derived)
    return out


def main(argv: list[str] | None = None, prog: str = "python -m oncofiles.secret_check") -> int:
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument(
        "--candidate-stdin",
        action="store_true",
        help="also check a candidate value for --key read from stdin",
    )
    parser.add_argument(
        "--key",
        choices=sorted(secrets_keys.BEARER_DERIVED_BY_NAME),
        default="inbound_address",
        help="which key the candidate is for (default inbound_address)",
    )
    args = parser.parse_args(argv)
    candidate = None
    if args.candidate_stdin:
        candidate = sys.stdin.read()
        if candidate.endswith("\n"):
            candidate = candidate[:-1]
    print(json.dumps(report(candidate, key=args.key), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
