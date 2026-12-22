"""#1516: the dry re-OCR compare counts words that mix scripts (synthetic text)."""

from unittest.mock import MagicMock

from oncofiles.curated import reocr, reocr_compare

FRONT = "---\ndoc_date: 2027-03-05\n---\n"


def test_mixed_script_words_counts_only_mixed_words():
    cyr_em = "\u043c"  # Cyrillic small em, looks like Latin m
    text = f"Krvny obraz ok\nhe{cyr_em}oglobin 2027\n\u043f\u0440\u0438\u0432\u0435\u0442 Caf\u00e9"
    assert reocr_compare.mixed_script_words(text) == 1  # pure Cyrillic and Latin words pass
    assert reocr_compare.mixed_script_words("") == 0
    assert reocr_compare.mixed_script_words("a1b 12,5 x_y") == 0  # digits and underscores split


def test_compare_reports_both_sides():
    today_body = "Vysledok he\u043coglobin v norme"
    today = FRONT + "<!-- page 1 -->\n" + today_body
    drive = MagicMock()
    drive.download_capped.side_effect = lambda fid, **kw: (
        today.encode() if fid == "side" else b"%PDF"
    )
    d = {"id": 7, "filename": "a.pdf", "gdrive_id": "src", "mime_type": "application/pdf",
         "structured_metadata": {"curated": {"sidecar_id": "side"}}}  # fmt: skip

    def reader(*a, **kw):
        return reocr.Reread(["Vysledok hemoglobin v norme"], "vision2", "qwen-local",
                            dpi=[150, 200])  # fmt: skip

    res = reocr_compare.compare_one(drive, d, None, reader=reader)
    assert res["words"]["mixed_script_words_today"] == 1
    assert res["words"]["mixed_script_words_new"] == 0
