"""Bounded list answers (#1063): a document list route shows the model the
newest ``LIST_PREVIEW_ROWS`` rows; the core adds "N more" from the tool result.

Synthetic data only (invented names and institutions, dates 2027+). The model
is a scripted fake of ``oncofiles.curated.llm.chat``; the network guard is active.
"""

from __future__ import annotations

import re
from datetime import date

import pytest

from oncofiles import source_refs
from oncofiles.chat import core, prompts, router
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from oncofiles.curated import llm
from oncofiles.models import DocumentCategory
from tests.helpers import PRIMARY_TEST_UUID, make_doc

A = PRIMARY_TEST_UUID
TODAY = "2027-06-05"
PRINCIPAL = "opatrovnik.zoznam@example.com"
INST = "NemocnicaBrezova"
MANY = 25
FEW = 7
PREVIEW = router.LIST_PREVIEW_ROWS
URL = source_refs.DASHBOARD_URL


@pytest.fixture(autouse=True)
def _chat_state(monkeypatch):
    core.reset_state()
    monkeypatch.setattr(core, "_today", lambda: TODAY)
    yield
    core.reset_state()


async def _seed(db, count: int) -> dict[int, str]:
    """``count`` documents of one institution, one per day from 2027-01-01."""
    await db.db.execute(
        "UPDATE patients SET display_name = ?, slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("Klara Zoznamova", "klara-zoznamova", PRINCIPAL, A),
    )
    await db.db.commit()
    days: dict[int, str] = {}
    for n in range(1, count + 1):
        day = date(2027, 1, n)
        name = f"{day:%Y%m%d}_KlaraZoznamova_{INST}_Labs_KontrolaKrvi.pdf"
        doc = make_doc(
            file_id=f"list_{n}",
            filename=name,
            original_filename=name,
            document_date=day,
            institution=INST,
            category=DocumentCategory.LABS,
            gdrive_id=f"gdlist{n}",
        )
        days[(await db.insert_document(doc, patient_id=A)).id] = day.isoformat()
    return days


class Fake:
    def __init__(self, answer):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, system, user, **kw):
        self.calls.append({"system": system, "user": user, "kw": kw})
        return self.answer(user) if callable(self.answer) else self.answer


def _newest_answer(user: str) -> str:
    """Name the newest document the model saw (from its own data block)."""
    ids = [int(m) for m in re.findall(r'"id":(\d+)', user)]
    newest = max(ids)
    return f"Najnovší dokument je z 2027-01-{MANY:02d} [doc {newest}]."


async def _ask(db, question, lang):
    return await core.answer_text(
        db,
        patient_id=A,
        principal=PRINCIPAL,
        messages=[{"role": "user", "content": question}],
        lang=lang,
    )


def _newest_ids(days: dict[int, str], n: int) -> set[int]:
    return {i for i, _d in sorted(days.items(), key=lambda kv: kv[1], reverse=True)[:n]}


@pytest.mark.parametrize(
    "question, lang",
    [
        ("Ktoré dokumenty sú z Nemocnice Brezová?", "sk"),
        ("Which documents are from Nemocnica Brezova?", "en"),
    ],
)
async def test_long_list_shows_ten_and_counts_the_rest(db, monkeypatch, question, lang):
    days = await _seed(db, MANY)
    fake = Fake(_newest_answer)
    monkeypatch.setattr(llm, "chat", fake)
    with chat_tools.record_results() as recorded:
        out = await _ask(db, question, lang)
    done = out["done"]
    assert out["error"] is None and done["route"] == "router:institution"
    assert done["result"] == "answered" and done["model_calls"] == 1
    # the tool fetched every document (the count comes from the tool result)
    fetched = [r for r in recorded if r.name == "search_documents"]
    assert len(fetched[0].data["documents"]) == MANY
    # the model saw only the newest ten, and was told so
    user = fake.calls[0]["user"]
    seen = {int(m) for m in re.findall(r'"id":(\d+)', user)}
    newest = _newest_ids(days, PREVIEW)
    assert seen == newest and len(seen) == PREVIEW
    assert prompts.list_preview_note(PREVIEW) in fake.calls[0]["system"]
    assert fake.calls[0]["kw"]["max_tokens"] == core.ROUTER_ANSWER_BUDGET
    # the deterministic line, in the question's language, right before the disclaimer
    more = prompts.more_rows(MANY - PREVIEW, lang, URL)
    assert str(MANY - PREVIEW) in more
    assert out["text"].endswith(more + "\n\n" + prompts.DISCLAIMER[lang])
    assert done["list_trimmed"] is True and done["rows_hidden"] == MANY - PREVIEW
    # citations only from rows the model saw
    cited = {c["document_id"] for c in out["citations"]}
    assert cited and cited <= newest
    # grounding passes, and the scorecard's independent re-check agrees
    assert done["grounding"]["ungrounded"] == 0
    q = chs.Question("q04", "institution", question, "answer", lang=lang)
    card = chs.card(q, out, recorded_texts=[r.text for r in recorded], today=TODAY,
                    lang=lang, citation_checks={}, seconds=1.0, run=1)  # fmt: skip
    assert card["ungrounded_shown"] == 0
    assert card["list_trimmed"] is True and card["rows_hidden"] == MANY - PREVIEW
    assert more not in chs.strip_fixed(out["text"], lang)
    lists = chs.totals([card])["lists"]
    assert lists == {"list_trimmed": 1, "rows_hidden": MANY - PREVIEW}


async def test_wants_list_question_sees_all_rows(db, monkeypatch):
    await _seed(db, MANY)
    fake = Fake(f"Dokumenty sú od 2027-01-01 do 2027-01-{MANY:02d}.")
    monkeypatch.setattr(llm, "chat", fake)
    with chat_tools.record_results() as recorded:
        out = await _ask(db, "Vypíš všetky dokumenty z Nemocnice Brezová.", "sk")
    done = out["done"]
    assert done["route"] == "router:institution"
    assert len(recorded[0].data["documents"]) == MANY
    assert prompts.list_preview_note(PREVIEW) not in fake.calls[0]["system"]
    assert fake.calls[0]["kw"]["max_tokens"] == core.LIST_ANSWER_BUDGET
    assert not done["list_trimmed"] and done["rows_hidden"] == 0
    assert prompts.strip_more_rows(out["text"]) == out["text"]


async def test_short_list_adds_no_line(db, monkeypatch):
    days = await _seed(db, FEW)
    fake = Fake(f"Najnovší dokument je z 2027-01-{FEW:02d} [doc {max(days)}].")
    monkeypatch.setattr(llm, "chat", fake)
    out = await _ask(db, "Ktoré dokumenty sú z Nemocnice Brezová?", "sk")
    done = out["done"]
    assert done["route"] == "router:institution" and done["result"] == "answered"
    seen = {int(m) for m in re.findall(r'"id":(\d+)', fake.calls[0]["user"])}
    assert seen == set(days)
    assert not done["list_trimmed"] and done["rows_hidden"] == 0
    assert prompts.strip_more_rows(out["text"]) == out["text"]
    assert prompts.list_preview_note(PREVIEW) not in fake.calls[0]["system"]


def test_list_preview_keeps_the_newest_rows_and_counts_the_rest():
    docs = [{"id": i, "filename": f"d{i}.pdf", "document_date": f"2027-02-{i:02d}"}
            for i in range(1, 15)]  # fmt: skip
    res = chat_tools.ToolResult("search_documents", {}, True, {"documents": docs}, "")
    shown, hidden = core.list_preview(res)
    assert hidden == 4 and [d["id"] for d in shown.data["documents"]] == list(range(14, 4, -1))
    assert '"id":4,' not in shown.text and res.data["documents"] == docs  # original untouched
    small = chat_tools.ToolResult("search_documents", {}, True, {"documents": docs[:3]}, "x")
    assert core.list_preview(small) == (small, 0)


def test_model_limit_stays_capped_only_the_router_raises_it():
    args, errors = chat_tools.clean_args("search_documents", {"limit": 500})
    assert not errors and args["limit"] == chat_tools.MAX_LIST_LIMIT
    args, _ = chat_tools.clean_args("search_documents", {"limit": 500}, router.LIST_FETCH_LIMIT)
    assert args["limit"] == router.LIST_FETCH_LIMIT


def test_more_rows_line_in_every_language_and_stripped():
    lines = {lang: prompts.more_rows(15, lang, URL) for lang in prompts.PHRASE_LANGS}
    assert len(set(lines.values())) == len(prompts.PHRASE_LANGS)
    for lang, line in lines.items():
        assert "15" in line and URL in line and "{" not in line, lang
        assert prompts.strip_more_rows(f"Odpoveď.\n\n{line}").strip() == "Odpoveď.", lang
    assert prompts.more_rows(15, "fr", URL) == lines["en"]  # any other language: English
    assert "Weitere Dokumente: 15" in lines["de"]


async def _seed_spread(db, count: int) -> dict[int, str]:
    """``count`` documents of one institution, one per day from 2027-01-01."""
    await db.db.execute(
        "UPDATE patients SET display_name = ?, slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("Klara Zoznamova", "klara-zoznamova", PRINCIPAL, A),
    )
    await db.db.commit()
    days: dict[int, str] = {}
    for n in range(count):
        day = date.fromordinal(date(2027, 1, 1).toordinal() + n)
        name = f"{day:%Y%m%d}_KlaraZoznamova_{INST}_Labs_Kontrola{n:03d}.pdf"
        doc = make_doc(
            file_id=f"spread_{n}",
            filename=name,
            original_filename=name,
            document_date=day,
            institution=INST,
            category=DocumentCategory.LABS,
            gdrive_id=f"gdspread{n}",
        )
        days[(await db.insert_document(doc, patient_id=A)).id] = day.isoformat()
    return days


async def test_scorecard_recheck_sees_the_rows_the_model_saw(db, monkeypatch):
    """eleventh-r3: a long list's full tool text omits middle rows under the
    byte budget, so the scorecard re-check (against recorded results) flagged
    the newest rows the model was shown. The trimmed result is recorded too."""
    big = 90
    await _seed_spread(db, big)

    def every_seen_row(user: str) -> str:
        rows = re.findall(r'"id":(\d+)[^}]*?"filename":"([^"]+)"', user)
        return "\n".join(f"- {fn} [doc {i}]" for i, fn in rows)

    monkeypatch.setattr(llm, "chat", Fake(every_seen_row))
    with chat_tools.record_results() as recorded:
        out = await _ask(db, "Ktoré dokumenty sú z Nemocnice Brezová?", "sk")
    done = out["done"]
    assert done["result"] == "answered" and done["list_trimmed"] is True
    assert done["grounding"]["ungrounded"] == 0
    docs = [r for r in recorded if r.name == "search_documents"]
    full = [r for r in docs if len(r.data["documents"]) == big]
    q = chs.Question("q04", "institution", "Ktoré dokumenty sú z Nemocnice Brezová?", "answer",
                     lang="sk")  # fmt: skip

    def ungrounded(results) -> int:
        card = chs.card(q, out, recorded_texts=[r.text for r in results], today=TODAY,
                        lang="sk", citation_checks={}, seconds=1.0, run=1)  # fmt: skip
        return card["ungrounded_shown"]

    # the full tool text alone (the pool before the fix) misses rows the model saw
    assert full and "items omitted" in full[0].text
    assert ungrounded(full) > 0
    # with the recorded preview the re-check agrees with the core's guard
    assert any(len(r.data["documents"]) == PREVIEW for r in docs)
    assert ungrounded(recorded) == 0
