"""Masked shapes of the dates a re-OCR / promotion would lose (#831 diagnostic).

A Tesseract-era sidecar loses "dates" the new local reading does not have; the
report must say whether those were real printed days or OCR noise that only
matches the date pattern, without ever carrying a date value: a top-5
histogram of masked shapes (digits 9, letters a) and plausible / implausible
counts. No guard or decision changes. Synthetic data only (dates 2027+); the
date literals are built from parts.
"""

from __future__ import annotations

import re
from datetime import date

import pytest

from oncofiles.curated import reocr
from oncofiles.curated.facts_rules import Vocabulary
from tests.test_curated_reocr import NOW
from tests.test_reocr_report_no_values import _drive_and_docs

# masked shapes, spelled with "d" so a line never holds several numbers
DMY = "dd.dd.dddd".replace("d", "9")
D_DMY = "d.dd.dddd".replace("d", "9")
D_D_Y = "d.d.dddd".replace("d", "9")
SHORT = "d.d.dd".replace("d", "9")
ISO = "dddd-dd-dd".replace("d", "9")
SPACED = "d. d. dddd".replace("d", "9")
Y = "2027"
SHAPE_RE = re.compile(r"[9a\W_ ]*")  # only 9, a, punctuation and spaces
TODAY = date(2027, 6, 1)


def _d(*parts: str, sep: str = ".") -> str:
    return sep.join(parts)


def _sidecar(body: str) -> str:
    return "---\ndoc_date: 2027-06-14\ndoc_type: Report\nextraction: tesseract\n---\n\n" + body


REAL = _d("19", "08", "2027")  # a real printed day
NOISE_MONTH = _d("1", "13", "2027")  # month thirteen: OCR noise
SHORT_YEAR = _d("3", "4", "27")  # two-digit year
KEPT = _d("2027", "06", "14", sep="-")


def _old() -> str:
    return _sidecar(
        f"Kontrola {REAL}\nRiadok {NOISE_MONTH}\nPoznamka {SHORT_YEAR}\nVysetrenie {KEPT}\n"
    )


def _new() -> str:
    return _sidecar(f"Kontrola\nRiadok\nPoznamka\nVysetrenie {KEPT}\n")


def test_profile_counts_shapes_and_plausibility():
    out = reocr.lost_date_profile(_old(), _new(), today=TODAY)
    assert out == {
        "lost_date_shapes": dict.fromkeys((D_DMY, SHORT, DMY), 1),
        "lost_dates_plausible": 1,
        "lost_dates_implausible": 2,
    }
    loss = reocr.token_loss(_old(), _new())
    assert loss["missing_dates"] == 3
    assert loss["lost_dates_plausible"] + loss["lost_dates_implausible"] == loss["missing_dates"]


def test_one_entry_per_lost_day_and_kept_days_do_not_count():
    other_form = _d("19", "8", "2027")  # same day as REAL, printed differently
    old = _sidecar(f"A {REAL}\nB {other_form}\nC {KEPT}\n")
    new = _sidecar(f"C {_d('14', '6', '2027')}\n")  # KEPT in the dotted form
    out = reocr.lost_date_profile(old, new, today=TODAY)
    assert out["lost_date_shapes"] == {DMY: 1}  # first printing's shape
    assert out["lost_dates_plausible"] == 1 and out["lost_dates_implausible"] == 0
    nothing = reocr.lost_date_profile(old, old, today=TODAY)
    assert nothing == {"lost_date_shapes": {}, "lost_dates_plausible": 0,
                       "lost_dates_implausible": 0}  # fmt: skip


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        (_d("19", "8", "2027"), True),
        (_d("29", "2", "2027"), False),  # not a leap year
        (_d("1", "1", "1899"), False),  # before 1900
        (_d("1", "1", "2028"), True),  # next year
        (_d("1", "1", "2029"), False),  # beyond next year
        (_d("3", "4", "27"), False),  # two-digit year
    ],
)
def test_plausible_day(key, ok):
    assert reocr.date_key_plausible(key, today=TODAY) is ok


def test_top_five_and_shape_mask():
    one = "1"
    nov = "11"
    jul = "07"
    may = " 5"
    y2 = Y[2:]
    days = [_d(str(d), one, Y) for d in range(1, 8)]  # D_D_Y shape, seven times
    longer = [_d(str(d), nov, Y) for d in range(20, 26)]  # DMY, six times
    spaced = [_d(str(d), may, " " + Y) for d in range(1, 3)]  # SPACED, twice
    iso = [_d(Y, jul, str(d), sep="-") for d in range(10, 13)]  # ISO, three times
    months = range(2, len(Y) + 2)  # four months
    short = [_d(one, str(m), y2) for m in months]  # SHORT, four times
    tail = [_d(nov, nov, Y)]  # DMY again
    old = _sidecar("\n".join(f"x {t}" for t in days + longer + spaced + iso + short + tail))
    out = reocr.lost_date_profile(old, _sidecar("nic"), today=TODAY)
    want = {DMY: 7, D_D_Y: 7}
    want |= {SHORT: 4, ISO: 3}
    want[SPACED] = 2
    assert out["lost_date_shapes"] == want
    assert len(out["lost_date_shapes"]) == reocr.LOST_DATE_SHAPES_TOP
    assert out["lost_dates_plausible"] + out["lost_dates_implausible"] == 23
    raw = "Abc.xd-ZZ dd/".replace("c", "3")
    raw = raw.replace("d", "7")
    raw += "1" * 30
    head = "aad.ad-aa dd/".replace("d", "9")
    cap = reocr.LOST_DATE_SHAPE_MAX
    assert reocr.date_shape(raw) == (head + "9" * cap)[:cap]
    assert len(reocr.date_shape(raw)) == cap


async def test_doc_result_and_promotion_entry_carry_shapes_only(db):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    drive, docs, reader = _drive_and_docs()
    rep = reocr.run_reocr(drive, drive.root, docs, vocab, dry_run=True, now=NOW, reader=reader)
    by_name = {d.filename: d for d in rep.documents}
    beta = by_name["SynthKontrolaBeta.pdf"]
    assert beta.missing_dates == 1 and beta.lost_date_shapes == {DMY: 1}
    assert beta.lost_dates_plausible == 1 and beta.lost_dates_implausible == 0
    assert "missing_dates" in beta.review_reasons  # decision unchanged
    for d in rep.to_dict()["documents"]:
        assert {"lost_date_shapes", "lost_dates_plausible", "lost_dates_implausible"} <= set(d)
        assert all(SHAPE_RE.fullmatch(s) for s in d["lost_date_shapes"])
    ev = reocr.evaluate_candidate(_old(), _new(), vocab)
    assert ev["missing_dates"] == 3 and len(ev["lost_date_shapes"]) == 3
    assert ev["lost_dates_plausible"] + ev["lost_dates_implausible"] == 3
