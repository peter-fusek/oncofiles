"""README family line: relatives named in the patient's documents (2026-12-16).

``classify.other_person_named`` holds a document that names another person
with the patient's surname and never the patient (#578). A visit transcript
where the patient's husband (the caregiver) is named, while the patient is
only addressed by her surname, was held for review. The README may now list
relatives on an optional line before §2:

    - **Family (not the patient):** Peter Novák; Tomáš Novák

(or ``**Rodina (nie pacient):**``). ``parse_contract`` reads it into
``Contract.family_names``; a listed relative is not "another person". A file
held ONLY for that reason is re-queued once the family line changes; any
other README change keeps it parked.

Synthetic only: invented names, README and transcripts (dates 2031+).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from oncofiles.curated import classify, review_codes, transcript
from oncofiles.curated.contract import family_digest, parse_contract
from oncofiles.curated.runner import (
    FAMILY_DIGEST_KEY,
    family_hold,
    probe,
    text_review_key,
    text_review_parked,
)
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX, README
from tests.test_transcript_document_type import (
    FOLDER,
    NOW,
    README_T,
    STAMPS,
    VISIT_COMPACT,
    Model,
    _drive,
    _run,
)

PID = PRIMARY_TEST_UUID
PATIENT_LINE = "- **Patient / Pacientka:** Jana Nováková (`JanaNovakova`)\n"
FIXTURES = Path(__file__).parent / "fixtures" / "curated"


def with_family(text: str, line: str) -> str:
    assert PATIENT_LINE in text
    return text.replace(PATIENT_LINE, PATIENT_LINE + line + "\n")


# ── contract ─────────────────────────────────────────────────────────────


def test_no_family_line_is_an_empty_set_and_every_fixture_parses_as_before():
    for path in sorted(FIXTURES.glob("README*.md")):
        c = parse_contract(path.read_text())
        assert c.family_names == frozenset()
    base = parse_contract(README)
    listed = parse_contract(with_family(README, "- **Family (not the patient):** Peter Novák"))
    # the line changes nothing else of the contract
    for attr in ("patient_display", "patient_token", "version", "folders", "known_tokens"):
        assert getattr(listed, attr) == getattr(base, attr)
    assert listed.birth_dates == base.birth_dates


@pytest.mark.parametrize(
    "line",
    [
        "- **Family (not the patient):** Peter Novák; Tomáš Novák",
        "- **Rodina (nie pacient):** Peter Novák; Tomáš Novák",
        "- **Family (not the patient) / Rodina (nie pacient):** Peter Novák;Tomáš Novák;",
        "**family (not the patient):** `Peter Novák` ; Tomáš  Novák",
    ],
)
def test_family_line_is_parsed_and_folded(line):
    c = parse_contract(with_family(README, line))
    assert c.family_names == frozenset({"peter novak", "tomas novak"})


def test_malformed_entries_are_ignored_never_an_error():
    line = (
        "- **Family (not the patient):** Peter; Peter Novák; R2D2 Novák; "
        "a b c d e; Mária Novák-Kováčová; ;"
    )
    c = parse_contract(with_family(README, line))
    assert c.family_names == frozenset({"peter novak", "maria novak-kovacova"})


def test_at_most_ten_names_and_only_before_section_two():
    names = "; ".join(f"Meno{chr(65 + i)} Novák" for i in range(12))
    c = parse_contract(with_family(README, f"- **Family (not the patient):** {names}"))
    assert len(c.family_names) == 10
    late = README.replace(
        "## 3. Controlled vocabularies",
        "**Family (not the patient):** Peter Novák\n\n## 3. Controlled vocabularies",
    )
    assert parse_contract(late).family_names == frozenset()


def test_family_digest_is_order_free_and_distinguishes_sets():
    a = family_digest(frozenset({"peter novak", "tomas novak"}))
    assert a == family_digest(["tomas novak", "peter novak"])
    assert a != family_digest(frozenset({"peter novak"}))
    assert family_digest(frozenset()) == family_digest(None)


# ── other_person_named ───────────────────────────────────────────────────

FAMILY = frozenset({"peter novak"})


@pytest.mark.parametrize(
    "text",
    [
        "Manžel Peter Novák bol pri rozhovore.",
        "Prítomný: NOVÁK Peter",
        "Rozprávali sme sa s Petrom Novákom.",
    ],
)
def test_a_listed_relative_is_not_another_person(text):
    assert classify.other_person_named("Jana Nováková", text) is not None
    assert classify.other_person_named("Jana Nováková", text, FAMILY) is None


def test_an_unlisted_relative_still_triggers_after_a_listed_one():
    text = "Manžel Peter Novák a syn Tomáš Novák boli pri rozhovore."
    assert classify.other_person_named("Jana Nováková", text, FAMILY) == "Tomáš Novák"


def test_a_listed_husband_never_covers_a_woman_of_the_family():
    text = "Dcéra Petra Nováková volala."
    assert classify.other_person_named("Jana Nováková", text, FAMILY) == "Petra Nováková"
    women = frozenset({"petra novakova"})
    assert classify.other_person_named("Jana Nováková", text, women) is None
    assert classify.other_person_named("Jana Nováková", "Peter Novák", women) == "Peter Novák"


def test_validate_passes_the_contract_family(monkeypatch):
    seen = []
    real = classify.other_person_named

    def spy(display, text, family=frozenset()):
        seen.append(family)
        return real(display, text, family)

    monkeypatch.setattr(classify, "other_person_named", spy)
    c = parse_contract(with_family(README, "- **Family (not the patient):** Peter Novák"))
    raw = {
        "doc_date": "2031-12-02", "doc_type": "Report", "institution": "NOU",
        "doctor": "MUDr. Jana Kováčová", "hospital": "OKB", "confidence": 0.95,
    }  # fmt: skip
    text = "Lekárska správa 02.12.2031 NOU. Sprievod: manžel Peter Novák."
    cls = classify.validate(c, raw, text, today=NOW.date())
    assert seen == [c.family_names]
    assert not any(review_codes.code_of(r) == "other_person" for r in cls.reasons)
    cls = classify.validate(parse_contract(README), raw, text, today=NOW.date())
    assert any(review_codes.code_of(r) == "other_person" for r in cls.reasons)


def test_transcript_classify_passes_the_contract_family(monkeypatch):
    seen = []
    real = transcript.other_person_named

    def spy(display, text, family=frozenset()):
        seen.append(family)
        return real(display, text, family)

    monkeypatch.setattr(transcript, "other_person_named", spy)
    c = parse_contract(with_family(README_T, "- **Family (not the patient):** Peter Novák"))
    cls = transcript.classify(c, {}, husband_talk(), doc_date="2031-12-02")
    assert seen == [c.family_names]
    assert not any(review_codes.code_of(r) == "other_person" for r in cls.reasons)


# ── the parking rule ─────────────────────────────────────────────────────


def test_family_hold_only_when_every_reason_names_another_person():
    sentence = "document names another person (Peter Novák), not Jana Nováková"
    assert family_hold([sentence]) and family_hold(sentence)
    assert not family_hold([sentence, transcript.NO_DATE_NOTE])
    assert not family_hold([]) and not family_hold(None)


def test_parked_follows_the_current_family_line():
    class It:
        id, modified, name = "f", "t", "n.txt"

    empty = family_digest(frozenset())
    held = frozenset({text_review_key("f", "t", "n.txt", family_digest_held=empty)})
    assert held == {("f", "t", "n.txt", ("@family", empty))}
    assert text_review_parked(held, It, parse_contract(README_T))
    listed = parse_contract(with_family(README_T, "- **Family (not the patient):** Peter Novák"))
    assert not text_review_parked(held, It, listed)
    assert text_review_parked(held, It, None)  # no contract read: stays parked


# ── the runner and the probe ─────────────────────────────────────────────


def husband_talk() -> str:
    said = (
        "Dobrý deň, pani Nováková, ako sa cítite?",
        "Lepšie, manžel Peter Novák ma priviezol.",
        "Kontrola znova o mesiac, tu na NOU, doktorka Kováčová.",
    )
    lines: list[str] = []
    for i, (stamp, words) in enumerate(zip(STAMPS, said, strict=True)):
        lines += [f"Speaker {i % 2 + 1} {stamp}", words, ""]
    return "\n".join(lines)


def _memory(report) -> frozenset:
    tool._text_reviews.pop(PID, None)
    tool._remember_text_reviews(PID, report.to_dict())
    return frozenset(tool._text_reviews[PID])


def _set_readme(d, text: str) -> None:
    d.items[d.find(d.root, "README.md")]["content"] = text.encode()


def test_a_transcript_held_for_the_husband_is_requeued_once_the_family_line_lists_him():
    d = _drive()
    src = d.add(f"nahravka {VISIT_COMPACT}.txt", d.folder[INBOX], husband_talk().encode())
    model = Model()
    first = _run(d, model)
    [doc] = first.documents
    assert doc["result"] == "review_needed"
    assert review_codes.codes_of(doc["reasons"]) == ["other_person"]
    assert doc["family_digest"] == family_digest(frozenset())
    reviewed = _memory(first)
    assert all(k[-1][0] == "@family" for k in reviewed)

    # an unrelated README change keeps it parked, no model call
    _set_readme(d, README_T + "\nPoznamka na koniec.\n")
    calls = model.calls
    assert probe(d, d.root, now=NOW, reviewed_text=reviewed).pending == {}
    parked = _run(d, model, reviewed_text=reviewed)
    assert parked.documents == [] and parked.awaiting_review and model.calls == calls

    # the family line lists the husband: work again, filed as a transcript
    _set_readme(d, with_family(README_T, "- **Family (not the patient):** Peter Novák"))
    assert src in probe(d, d.root, now=NOW, reviewed_text=reviewed).pending
    filed = _run(d, model, reviewed_text=reviewed)
    [doc] = filed.documents
    assert doc["result"] == "filed" and doc["to"].startswith(f"{FOLDER}/")
    assert d.items[src]["parent"] == d.folder[FOLDER]


def test_a_report_without_a_recorded_digest_counts_as_no_family_line():
    report = {
        "documents": [
            {
                "source": "n.txt",
                "result": "review_needed",
                "reasons": ["document names another person (Peter Novák), not Jana Nováková"],
                "text_source": {"id": "f", "modified": "t"},
            }
        ]
    }
    tool._text_reviews.pop(PID, None)
    tool._remember_text_reviews(PID, report)
    assert tool._text_reviews[PID] == {("f", "t", "n.txt", ("@family", family_digest(set())))}


class _Propose:
    def __init__(self):
        self.calls = 0

    def __call__(self, contract, text):
        self.calls += 1
        return {
            "doc_date": "2031-12-02", "doc_type": "Report", "institution": "NOU",
            "doctor": "MUDr. Jana Kováčová", "hospital": "OKB", "confidence": 0.95,
            "summary": "Správa.",
        }  # fmt: skip


def _scan_run(d, propose, extract):
    from oncofiles.curated.runner import RunOptions, run_curated

    o = RunOptions(now=NOW, run_id="family-test", dry_run=False)
    return run_curated(d, d.root, o, extract_fn=extract, propose_fn=propose)


def test_a_scan_held_for_the_husband_is_reclassified_from_its_sidecar_without_ocr():
    from tests.test_curated_runner import fake_extract

    reads = []

    def extract(name, content, mime="", *, min_text_chars=100):
        reads.append(name)
        return fake_extract(name, content, mime, min_text_chars=min_text_chars)

    d = _drive()
    text = "Lekárska správa 02.12.2031 NOU. Sprievod: manžel Peter Novák."
    src = d.add("scan.pdf", d.folder[INBOX], text.encode())
    propose = _Propose()
    first = _scan_run(d, propose, extract)
    [doc] = first.documents
    assert review_codes.codes_of(doc["reasons"]) == ["other_person"]
    side = d.find(d.folder[INBOX], "scan.pdf.md")
    assert f"{FAMILY_DIGEST_KEY}:" in d.items[side]["content"].decode()
    assert reads == ["scan.pdf"]

    # an unrelated README change: still parked
    _set_readme(d, README_T + "\nPoznamka na koniec.\n")
    assert probe(d, d.root, now=NOW).pending == {}
    again = _scan_run(d, propose, extract)
    assert again.documents == [] and again.awaiting_review and propose.calls == 1

    # the family line lists him: re-classified from the kept text, no new read
    _set_readme(d, with_family(README_T, "- **Family (not the patient):** Peter Novák"))
    assert src in probe(d, d.root, now=NOW).pending
    filed = _scan_run(d, propose, extract)
    [doc] = filed.documents
    assert doc["result"] == "filed" and doc.get("requeued") == "family_names"
    assert reads == ["scan.pdf"] and propose.calls == 2


def test_a_scan_held_for_an_unlisted_son_is_held_again_and_parked():
    from tests.test_curated_runner import fake_extract

    d = _drive()
    text = "Lekárska správa 02.12.2031 NOU. Pacient: Tomáš Novák."
    d.add("scan.pdf", d.folder[INBOX], text.encode())
    propose = _Propose()
    _scan_run(d, propose, fake_extract)
    _set_readme(d, with_family(README_T, "- **Family (not the patient):** Peter Novák"))
    second = _scan_run(d, propose, fake_extract)
    [doc] = second.documents
    assert review_codes.codes_of(doc["reasons"]) == ["other_person"]
    # judged against the new family line: parked until the line changes again
    assert probe(d, d.root, now=NOW).pending == {}
    third = _scan_run(d, propose, fake_extract)
    assert third.documents == [] and propose.calls == 2
