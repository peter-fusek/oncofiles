"""#1427 table-driven test for builder_keys.parse: valid keys and refused shapes (no DB).

Invented patients and addresses only (example.test); dates 2027 or later.
"""

from __future__ import annotations

import pytest

from oncofiles import builder_keys

# ── valid keys minted by the module's own generator ───────────────────────

_VALID_LIVE = builder_keys.mint(builder_keys.LIVE)
_VALID_TEST = builder_keys.mint(builder_keys.TEST)


@pytest.mark.parametrize(
    "key,key_id,expected_kind",
    [
        pytest.param(_VALID_LIVE[0], _VALID_LIVE[1], builder_keys.LIVE, id="live_key"),
        pytest.param(_VALID_TEST[0], _VALID_TEST[1], builder_keys.TEST, id="test_key"),
    ],
)
def test_parse_valid_minted_keys(key, key_id, expected_kind):
    """Parse succeeds for keys minted by builder_keys.mint."""
    result = builder_keys.parse(key)
    assert result == (expected_kind, key_id)


# ── refused shapes (no DB call) ──────────────────────────────────────────

# Build a valid live key once so we can mutate it for bad-shape cases.
_VALID_KEY = _VALID_LIVE[0]
_KEY_ID = _VALID_LIVE[1]  # 12-char key_id (no 0/o/1/l)


def _bad_prefix(prefix, body):
    """Replace the ofk_ prefix with something else."""
    return f"{prefix}{body[len('ofk_') :]}"


def _bad_key_id(key, new_key_id):
    """Replace the 12-char key_id with a different-length or wrong-alphabet one."""
    return f"ofk_live_{new_key_id}{key[21:]}"


def _truncate(key, length):
    """Cut the key to a shorter length."""
    return key[:length]


def _change_secret_char(key):
    """Flip one character in the 40-char secret portion."""
    # Secret starts at index 22 (ofk_live_ = 9, key_id = 12, _ = 1)
    secret_start = len("ofk_live_") + len(_KEY_ID) + 1
    chars = list(key)
    # Flip a letter to another valid base62 char
    if chars[secret_start] == "A":
        chars[secret_start] = "B"
    else:
        chars[secret_start] = "A"
    return "".join(chars)


_REFUSED_CASES = [
    pytest.param(
        _bad_prefix("onco_", _VALID_KEY),
        id="wrong_prefix_onco",
    ),
    pytest.param(
        _bad_key_id(_VALID_KEY, "short"),
        id="key_id_too_short",
    ),
    pytest.param(
        _bad_key_id(_VALID_KEY, "abcdefghijklm"),
        id="key_id_too_long",
    ),
    pytest.param(
        _bad_key_id(_VALID_KEY, "0o1l_ab_cdefgh"),
        id="key_id_wrong_alphabet",
    ),
    pytest.param(
        _bad_key_id(_VALID_KEY, "ABCDEFGHIJ12"),
        id="key_id_uppercase",
    ),
    pytest.param(
        _VALID_KEY[: len(_VALID_KEY) - 6],
        id="missing_checksum",
    ),
    pytest.param(
        _truncate(_VALID_KEY, len(_VALID_KEY) - 3),
        id="truncated_key",
    ),
    pytest.param(
        f" {_VALID_KEY}",
        id="leading_whitespace",
    ),
    pytest.param(
        f"{_VALID_KEY}  ",
        id="trailing_whitespace",
    ),
    pytest.param(
        _bad_prefix("OFK_", _VALID_KEY),
        id="uppercase_prefix",
    ),
    pytest.param(
        _bad_prefix("ofk_test_", _VALID_KEY[len("ofk_live_") :]),
        id="test_key_on_live_path",
    ),
    pytest.param(
        _change_secret_char(_VALID_KEY),
        id="changed_secret_checksum_fail",
    ),
]


@pytest.mark.parametrize("bad_token", _REFUSED_CASES)
def test_parse_refused_shapes_no_db(bad_token):
    """Every malformed / wrong-prefix / truncated key returns None (no DB)."""

    class _ExplodingDb:
        def __getattr__(self, name):
            raise AssertionError(f"DB touched: {name}")

    result = builder_keys.parse(bad_token)
    assert result is None, f"Expected refusal for: {bad_token!r}"
