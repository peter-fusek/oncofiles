# ruff: noqa: F811 - the #950 fixtures are imported and used as test arguments
"""Quarantine sender display: the address is shown exactly as received or not
at all, a From that only reads as the caregiver's address is treated as an
unverified claim, and an unknown sender's address is labelled not verified.

Synthetic only: invented addresses, file names and bytes. No network.
"""

from __future__ import annotations

import html
from pathlib import Path

import pytest

from oncofiles import inbound_quarantine, server
from tests.test_950_inbound_address import (  # noqa: F401 - fixtures used by name
    CARER,
    PID,
    STRANGER,
    _env,
    drive,
    idb,
    mails,
)
from tests.test_950_quarantine import (  # noqa: F401 - the autouse env fixture
    _quarantine_env,
    get_page,
    links,
    notices,
    quarantine_one,
    rows,
)

NOT_SHOWN_SK = inbound_quarantine.SENDER_NOT_SHOWN_TEXT["sk"]
NOT_SHOWN_EN = inbound_quarantine.SENDER_NOT_SHOWN_TEXT["en"]


@pytest.mark.parametrize(
    "raw",
    [
        "plain.person@example.com",
        "Display Name <plain.person@example.com>",
        "first+tag@example.com",
    ],
)
def test_an_ordinary_address_is_shown_as_received(raw):
    shown = inbound_quarantine.safe_sender(raw)
    assert shown == raw.split("<")[-1].rstrip(">")
    assert inbound_quarantine.sender_shown(shown)


@pytest.mark.parametrize(
    "raw",
    [
        "pers=on@example.com",
        "pers'on@example.com",
        "pers%on@example.com",
        "a" * 250 + "@example.com",
        "",
    ],
)
def test_an_unusual_address_is_not_shown_rather_than_shortened(raw):
    shown = inbound_quarantine.safe_sender(raw)
    assert shown == inbound_quarantine.SENDER_NOT_SHOWN
    assert not inbound_quarantine.sender_shown(shown)
    assert inbound_quarantine.sender_display(shown, "sk") == NOT_SHOWN_SK
    assert inbound_quarantine.sender_display(shown, "en") == NOT_SHOWN_EN


def _variant(addr: str, char: str) -> str:
    local, domain = addr.split("@")
    return f"{local}{char}@{domain}"


@pytest.mark.parametrize("char", ["=", "'", "%", "&"])
async def test_a_from_reading_as_the_caregiver_is_an_unverified_claim(idb, drive, mails, char):
    sender = _variant(CARER, char)
    result = await quarantine_one(idb, sender=sender)
    assert result.outcome == "quarantined" and drive.files == []
    [item] = await rows(idb, "SELECT refusal_reason FROM inbound_quarantine")
    assert item["refusal_reason"] == "auth_failed"
    # no approve link anywhere; the address is not shown as the caregiver's
    tokens = await rows(idb, "SELECT action FROM inbound_quarantine_tokens")
    assert [t["action"] for t in tokens] == ["reject"]
    [note] = notices(mails)
    assert "Schváliť:" not in note["text"] and "Approve:" not in note["text"]
    assert f"Odosielateľ: {CARER}" not in note["text"]
    assert NOT_SHOWN_SK in note["text"]
    view = await inbound_quarantine.dashboard_view(idb, PID, caregiver=True)
    [card] = view["items"]
    assert card["sender_shown"] is False and card["sender"] != CARER
    assert card["reason"] == "auth_failed"


async def test_unknown_sender_is_labelled_not_verified_everywhere(idb, drive, mails):
    await quarantine_one(idb, sender=STRANGER)
    [note] = notices(mails)
    assert f"Odosielateľ: {STRANGER}" in note["text"]
    assert inbound_quarantine.UNVERIFIED_TEXT["sk"] in note["text"]
    approve = links(note["text"])[0]
    body = html.unescape((await get_page(idb, approve)).body.decode())
    assert STRANGER in body
    # U-107: one language, the notice's (Slovak here)
    assert inbound_quarantine.UNVERIFIED_TEXT["sk"] in body
    assert inbound_quarantine.UNVERIFIED_TEXT["en"] not in body
    view = await inbound_quarantine.dashboard_view(idb, PID, caregiver=True)
    [card] = view["items"]
    assert card["sender"] == STRANGER and card["sender_shown"] is True
    assert card["reason"] == "unknown_sender"


async def test_page_of_an_unshown_sender_uses_the_neutral_text(idb, drive, mails):
    await quarantine_one(idb, sender="odd=sender@example.com")
    [note] = notices(mails)
    assert NOT_SHOWN_SK in note["text"]
    approve = links(note["text"])[0]
    body = (await get_page(idb, approve)).body.decode()
    assert NOT_SHOWN_SK in body and NOT_SHOWN_EN not in body  # U-107: one language
    assert "oddsender@example.com" not in body


def test_notice_text_in_english_labels_an_unknown_sender():
    entries = [
        {
            "sender": "clinic@example.com",
            "count": 1,
            "files": [("PDF", 1024)],
            "reason": "unknown_sender",
            "approve": "https://oncofiles.com/q/a",
            "reject": "https://oncofiles.com/q/b",
        }
    ]
    _, text = inbound_quarantine.notice_text(entries, 0, "en")
    assert "Sender: clinic@example.com" in text
    assert inbound_quarantine.UNVERIFIED_TEXT["en"] in text
    assert inbound_quarantine.UNVERIFIED_TEXT["sk"] not in text


def test_dashboard_card_has_both_labels():
    js = (Path(server.__file__).parent / "dashboard.js").read_text()
    assert "adresa neoverená" in js and "address not verified" in js
    assert NOT_SHOWN_SK in js and NOT_SHOWN_EN in js
