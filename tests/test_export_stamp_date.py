"""List exports filed by their printed export stamp (maintainer decision 2026-12-10).

A list exported from a health portal and printed to PDF has no single
clinical date. When the model returns no usable date, the curated runner
files it by the ONE full date + clock time printed identically on every page
(``classify.printed_export_stamp``) and records ``doc_date_kind: exported``.
That date is never lent to a fact. Synthetic data only (invented, 2027+).
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from oncofiles.curated import classify, indexer, verifier, verifier_clinical
from oncofiles.curated.contract import parse_contract
from oncofiles.curated.runner import RunOptions, run_curated
from oncofiles.tools.curated import _lendable_day
from tests.test_curated_runner import INBOX, LABS, README, FakeDrive, fake_extract

CONTRACT = parse_contract(README)  # README birth date: 1970-02-03
TODAY = date(2027, 12, 20)
NOW = datetime.fromisoformat("2027-12-20T06:30:00+00:00")
BASE = "JanaNovakova-NOU-Labs-Kovacova-OKB"


def pages(*bodies: str) -> str:
    return "\n\n".join(f"<!-- page {i} -->\n{b}" for i, b in enumerate(bodies, 1))


def listing(stamp: str, n: int = 3, *, skip: int | None = None) -> str:
    """``n`` pages of an invented list export, each with the print stamp in
    its footer (except page ``skip``)."""
    out = []
    for i in range(1, n + 1):
        body = f"Zoznam ockovani\nPolozka {i}: vakcina A\nStrana {i}/{n}"
        if i != skip:
            body += f"\nVytlacene {stamp}"
        out.append(body)
    return pages(*out)


def raw(doc_date=None):
    return {
        "doc_date": doc_date,
        "doc_type": "Labs",
        "institution": "NOU",
        "doctor": "MUDr. Jana Kováčová",
        "hospital": "OKB",
        "confidence": 0.95,
    }


def validate(text, doc_date=None, **kw):
    kw.setdefault("export_stamp", True)
    return classify.validate(CONTRACT, raw(doc_date), text, today=TODAY, **kw)


# ── the stamp rule ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "stamp, iso",
    [
        ("12.11.2027 10:27", "2027-11-12"),
        ("12. 11. 2027, 10:27:05", "2027-11-12"),
        ("2027-11-12T10:27:00", "2027-11-12"),
        ("2027-11-12 10:27", "2027-11-12"),
        ("12.XI.2027 10:27", "2027-11-12"),  # #1168: a Roman month
        ("25/11/2027, 10:27", "2027-11-25"),  # day first, unambiguous
        ("11/25/2027, 10:27 AM", "2027-11-25"),  # month first, unambiguous
        ("11/11/2027, 10:27", "2027-11-11"),  # both the same: no swap possible
    ],
)
def test_a_stamp_on_every_page_files_the_list(stamp, iso):
    cls = validate(listing(stamp))
    assert not cls.review_needed, cls.reasons
    assert cls.date_kind == classify.DATE_KIND_EXPORTED
    assert cls.fields.date == iso.replace("-", "")
    assert classify.EXPORT_STAMP_FLAG in cls.flags


@pytest.mark.parametrize(
    "text, why",
    [
        (listing("12.11.2027 10:27", skip=2), "missing on one page"),
        (
            pages(
                "Zoznam\nVytlacene 12.11.2027 10:27",
                "Zoznam\nVytlacene 12.11.2027 10:28",
            ),
            "the time differs",
        ),
        (
            pages(
                "Zoznam\nVytlacene 12.11.2027 10:27\nAktualizovane 01.11.2027 08:00",
                "Zoznam\nVytlacene 12.11.2027 10:27\nAktualizovane 01.11.2027 08:00",
            ),
            "two different stamps on every page",
        ),
        (listing("03.02.1970 10:27"), "the README birth date"),
        (listing("12.01.2028 10:27"), "in the future"),
        (listing("12.11.1899 10:27"), "before 1900"),
        (listing("12.11.2027"), "no clock time"),
        (listing("12/11/27, 10:27"), "a two-digit year"),
        (listing("05/11/2027, 10:27"), "day and month could be swapped"),
        (listing("31.02.2027 10:27"), "not a calendar day"),
        (listing("12.11.2027 25:27"), "not a clock time"),
        ("Zoznam\nVygenerovane 12.11.2027 10:27\nAktualizovane 01.11.2027 08:00", "two stamps"),
        (pages("Zoznam\nVygenerovane 12.11.2027 10:27\nZmena 13.11.2027 09:00"), "two, one page"),
        ("Zoznam\nVygenerovane 12.11.2027 10:27\nPolozka 31.02.2027 10:00", "unreadable token"),
        ("Zoznam\nVygenerovane 05/11/2027, 10:27", "swappable, unmarked"),
        ("Zoznam\nVygenerovane 03.02.1970 10:27", "birth date, unmarked"),
        ("Zoznam\nVygenerovane 12.11.2027", "no clock time, unmarked"),
    ],
)
def test_no_fallback_stays_in_review(text, why):
    cls = validate(text)
    assert cls.review_needed and cls.fields is None, why
    assert "no valid clinical date" in cls.reasons, why
    assert cls.date_kind is None


@pytest.mark.parametrize(
    "text",
    [
        "Zoznam ockovani\nVygenerovane 12.11.2027 10:27\nPolozka A",  # no markers
        pages("Zoznam ockovani\nVygenerovane 12.11.2027 10:27"),  # one marked page
        # the same token twice counts once
        "Vygenerovane 12.11.2027 10:27\nZoznam\nVygenerovane 12.11.2027 10:27",
        # entry dates without a clock time do not block it (a list holds many)
        "Zoznam\n01.03.2027 vakcina A\n2027-05-04 vakcina B\nVygenerovane 12.11.2027 10:27",
    ],
)
def test_the_only_date_and_time_of_an_unmarked_or_one_page_text_files_it(text):
    cls = validate(text)
    assert not cls.review_needed, cls.reasons
    assert cls.date_kind == classify.DATE_KIND_EXPORTED and cls.fields.date == "20271112"


def test_a_model_date_always_wins():
    text = listing("12.11.2027 10:27") + "\nOdber 05.11.2027"
    cls = validate(text, "2027-11-05")
    assert cls.date_kind is None and cls.fields.date == "20271105"


def test_a_rejected_model_date_is_no_fallback():
    """Only the case without a usable date (the no-date review) falls back."""
    cls = validate(listing("12.11.2027 10:27"), "2027-11-05")  # not printed
    assert cls.review_needed and cls.fields is None
    assert any("does not appear" in r for r in cls.reasons)


def test_off_by_default():
    cls = validate(listing("12.11.2027 10:27"), export_stamp=False)
    assert cls.review_needed and cls.date_kind is None
    assert (
        classify.validate(CONTRACT, raw(), listing("12.11.2027 10:27"), today=TODAY).fields is None
    )


def test_other_hard_checks_still_apply():
    cls = classify.validate(
        CONTRACT, {**raw(), "confidence": 0.2}, listing("12.11.2027 10:27"),
        today=TODAY, export_stamp=True,
    )  # fmt: skip
    assert cls.review_needed and any("confidence" in r for r in cls.reasons)


# ── runner: sidecar key, report count, dry-run preview ───────────────


def _drive(text: str):
    d = FakeDrive()
    d.add("export.pdf", d.folder[INBOX], text.encode(), modified="2027-12-03T04:05:06Z")
    return d


def _run(d, **opts):
    o = RunOptions(now=NOW, run_id="test-run", **opts)
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=lambda c, t: raw())


def test_real_run_files_with_the_exported_kind_and_counts_it():
    d = _drive(listing("12.11.2027 10:27"))
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    name = f"20271112-{BASE}.pdf"
    assert name in d.names(d.folder[LABS])
    side = d.items[d.find(d.folder[LABS], name + ".md")]["content"].decode()
    front, _ = indexer.parse_sidecar(side)
    assert front["doc_date"] == "2027-11-12"
    assert front["doc_date_kind"] == "exported"
    assert r.export_date_fallback == 1
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "filed" and doc["date_source"] == "export_stamp"
    # the read model keeps the kind; the date itself reads as any document date
    (rec,) = [x for x in indexer.scan(d, d.root).records if x.filename == name]
    assert rec.metadata["doc_date_kind"] == "exported"
    assert rec.document_date == date(2027, 11, 12)


def test_dry_run_previews_it_and_writes_nothing():
    d = _drive(listing("12.11.2027 10:27"))
    r = _run(d)
    assert d.writes == []
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "filed" and doc["date_source"] == "export_stamp"
    assert r.export_date_fallback == 1


def test_stamp_missing_on_a_page_stays_in_the_inbox():
    d = _drive(listing("12.11.2027 10:27", skip=3))
    r = _run(d, dry_run=False)
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "review_needed" and "date_source" not in doc
    assert r.export_date_fallback == 0


def test_clinical_sidecars_have_no_kind_key():
    d = FakeDrive()
    d.add("scan.pdf", d.folder[INBOX], b"Vysledky 12.11.2027", modified="2027-12-03T04:05:06Z")
    o = RunOptions(now=NOW, run_id="test-run", dry_run=False)
    r = run_curated(
        d, d.root, o, extract_fn=fake_extract, propose_fn=lambda c, t: raw("2027-11-12")
    )
    assert r.status == "ok", r.message
    side = d.items[d.find(d.folder[LABS], f"20271112-{BASE}.pdf.md")]["content"].decode()
    assert "doc_date_kind" not in side
    assert r.export_date_fallback == 0


# ── the export date is never lent to a fact ──────────────────────────


def test_lendable_day_drops_an_export_date():
    assert _lendable_day({"doc_date_kind": "exported"}, "2027-11-12") is None
    assert _lendable_day({}, "2027-11-12") == "2027-11-12"
    assert _lendable_day(None, "2027-11-12") == "2027-11-12"


def test_lab_item_without_its_own_date_is_never_machine_dated_by_the_export():
    from tests.test_933_lab_gate_prereqs import VOCAB as LAB_VOCAB
    from tests.test_933_lab_gate_prereqs import cand

    page = "Zoznam vysledkov\nCRP 17,3 mg/l\nVytlacene 12.11.2027 10:27"
    c = cand(date_as_printed=None, date_role=None, date_evidence=None)
    for category in ("labs", "report", None):
        # the job passes no document date for an exported list (_lendable_day)
        f = verifier.verify(c, page_text=page, vocab=LAB_VOCAB, report_date=None,
                            document_category=category)  # fmt: skip
        assert f["verification"] == "unverified"
        assert f["occurred_at"] != "2027-11-12"


def test_clinical_marker_on_a_lab_list_takes_no_export_date():
    from tests.test_933_lab_gate_prereqs import VOCAB as LAB_VOCAB

    page = "Zoznam vysledkov\nPSA negativny\nVytlacene 12.11.2027 10:27"
    item = verifier_clinical.verify_item(
        {"kind": "biomarkers", "page_number": 1, "evidence": "PSA negativny",
         "marker_as_printed": "PSA", "result_as_printed": "negativny"},
        page_text=page, vocab=LAB_VOCAB, report_date=None, document_category="labs",
    )  # fmt: skip
    assert item["verification"] == "unverified"
    assert "date_missing" in item["reasons"]
    assert "date" not in item["dates"]


# ── requeue of sidecars held for "no date" before this rule ───────────


def _held(monkeypatch, text: str, propose=None):
    """An inbox file held for "no valid clinical date" by a run without the rule."""
    d = _drive(text)
    with monkeypatch.context() as m:
        m.setattr(classify, "printed_export_stamp", lambda *a: None)
        r = _run(d, dry_run=False)
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "review_needed" and doc["reasons"] == ["no valid clinical date"]
    return d


def _no_extract(*a, **kw):
    raise AssertionError("a requeued document is never read or OCR'd again")


def _run_kept(d, propose, **opts):
    o = RunOptions(now=NOW, run_id="test-run-2", **opts)
    return run_curated(d, d.root, o, extract_fn=_no_extract, propose_fn=propose)


UNMARKED = "Zoznam ockovani\n01.03.2027 vakcina A\nVygenerovane 12.11.2027 10:27"


def test_a_held_no_date_list_is_requeued_and_filed_from_its_kept_text(monkeypatch):
    from oncofiles.curated.runner import probe

    d = _held(monkeypatch, UNMARKED)
    assert list(probe(d, d.root, now=NOW).pending.values()) == [f"{INBOX}/export.pdf"]
    r = _run_kept(d, lambda c, t: raw(), dry_run=False)
    assert r.status == "ok", r.message
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "filed", doc
    assert doc["requeued"] == "export_stamp" and doc["date_source"] == "export_stamp"
    name = f"20271112-{BASE}.pdf"
    side = d.items[d.find(d.folder[LABS], name + ".md")]["content"].decode()
    front, _ = indexer.parse_sidecar(side)
    assert front["doc_date_kind"] == "exported" and front["extraction"] == "text_layer"
    assert "export_stamp_tried" not in front
    assert r.export_date_fallback == 1


def test_a_requeued_list_that_fails_again_stays_parked(monkeypatch):
    from oncofiles.curated.runner import probe

    d = _held(monkeypatch, UNMARKED)
    r = _run_kept(d, lambda c, t: {**raw(), "confidence": 0.2}, dry_run=False)
    (doc,) = [x for x in r.documents if x["source"] == "export.pdf"]
    assert doc["result"] == "review_needed" and doc["requeued"] == "export_stamp"
    side = d.items[d.find(d.folder[INBOX], "export.pdf.md")]["content"].decode()
    front, _ = indexer.parse_sidecar(side)
    assert front["export_stamp_tried"] is True and front["review_needed"] is True
    assert probe(d, d.root, now=NOW).pending == {}
    r3 = _run_kept(d, lambda c, t: raw(), dry_run=False)
    assert not [x for x in r3.documents if x["source"] == "export.pdf"]
    assert r3.awaiting_review == [f"{INBOX}/export.pdf"]


def test_other_reasons_or_no_stamp_are_never_requeued(monkeypatch):
    from oncofiles.curated.runner import probe

    # no stamp in the kept text
    d = _held(monkeypatch, "Zoznam ockovani\n01.03.2027 vakcina A")
    assert probe(d, d.root, now=NOW).pending == {}
    # a second reason besides the no-date one
    d2 = _drive(UNMARKED)
    with monkeypatch.context() as m:
        m.setattr(classify, "printed_export_stamp", lambda *a: None)
        _run(d2, dry_run=False)
    side_id = d2.find(d2.folder[INBOX], "export.pdf.md")
    text = (
        d2.items[side_id]["content"]
        .decode()
        .replace('"no valid clinical date"]', '"no valid clinical date", "institution unknown"]')
    )
    d2.items[side_id]["content"] = text.encode()
    assert "export.pdf" not in " ".join(probe(d2, d2.root, now=NOW).pending.values())
