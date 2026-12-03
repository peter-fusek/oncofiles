"""The imaging requests split a long page by lines (#1104, llm-clinical-v15).

Production finding (counts only): the imaging pass of a visit-report page
came back truncated (finish=length) as a whole page AND as one of its two
line halves, so the page, and with it the whole document, was not assessed.
The #773 split did run; two halves were simply not enough, and the lab's
density split counts result-like segments (a letter and a digit), which an
imaging finding ("Slezina bez zmeny.") does not have.

Now the imaging requests use the density split with LINE units
(``DensitySplit.by_lines``): a page with many item lines goes as parts right
away, a truncated answer is retried as parts of at most ten item lines, and
every part carries the page's earlier dated / heading lines as "Context:", so
an item below a block heading still names its examination and date.

Synthetic data only: invented pages dated 2031, built from named constants.
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated.facts_rules import Vocabulary

DOB = "2030-01-02"  # invented
VISIT_DAY = "2031-03-03"
HEADING = "CT staging: 9.1.2031"
ORGANS = [f"Orgán{chr(ord('A') + i)}" for i in range(24)]  # invented organ names
FINDING_LINES = [f"{o} bez zmeny." for o in ORGANS]
VISIT = "\n".join(["Ambulantná kontrola 3.3.2031, onkológia", HEADING, *FINDING_LINES,
                   "Pokračovať v liečbe."])  # fmt: skip


def _finding_for(line: str) -> dict:
    return lx._item("findings", site_as_printed=line.split()[0], finding_as_printed="bez zmeny",
                    presence="present", exam_as_printed="CT staging",
                    exam_date_as_printed="9.1.2031", date_evidence=HEADING,
                    context="quoted_examination", evidence=line)  # fmt: skip


def _item_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.endswith(" bez zmeny.")]


class Model:
    """A fake local model: the oncology request answers empty; the imaging
    request truncates when asked for more than ``fits`` finding lines, else
    returns one finding per line of the part's Text."""

    def __init__(self, fits: int) -> None:
        self.fits = fits
        self.imaging_users: list[str] = []

    def __call__(self, system, user, info=None, **kw):
        info = info if info is not None else {}
        if system == lx.SYSTEM_PROMPT:
            info["finish_reason"] = "stop"
            return json.dumps({k: [] for k in lx.PROFILE_KINDS[lx.ONCOLOGY]})
        assert system == lx.IMAGING_SYSTEM_PROMPT
        self.imaging_users.append(user)
        text = user.split("\nText:\n", 1)[1] if "\nText:\n" in user else user
        lines = _item_lines(text)
        if len(lines) > self.fits:
            info["finish_reason"] = "length"
            return '{"lesions": [], "findings": [' + '{"site_as_printed": "x"},' * 50
        info["finish_reason"] = "stop"
        answer = {"lesions": [], "findings": [_finding_for(x) for x in lines], "conclusions": []}
        return json.dumps(answer, ensure_ascii=False)


async def _extract(db, model, page=VISIT):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        return lx.extract_document(
            [(1, page)], vocab=vocab, report_date=VISIT_DAY, birth_dates={DOB}, chat=model,
            document_category="report",
        )  # fmt: skip


def test_imaging_requests_split_by_lines_and_the_lab_request_is_unchanged():
    assert lx.IMAGING_DENSITY.by_lines and {lx.IMAGING, lx.IMAGING_REPORT} == lx.IMAGING_PROFILES
    assert not xcall.DensitySplit().by_lines  # the lab extractor keeps its segment count
    assert '"Context:"' in lx.IMAGING_SYSTEM_PROMPT and '"Context:"' in (
        lx.IMAGING_REPORT_SYSTEM_PROMPT
    )
    assert '"Context:"' not in lx.SYSTEM_PROMPT  # the oncology request is unchanged
    # findings hold no digit: the segment count never sees them, the line count does
    assert xcall.count_result_segments(VISIT, commas=False) < len(FINDING_LINES)
    assert xcall.count_text_lines(VISIT) == len(FINDING_LINES) + 3  # visit line, heading, plan
    assert not xcall.text_line("CT staging:") and xcall.text_line("Slezina bez zmeny.")


def test_every_part_carries_the_block_heading_as_context():
    parts = xcall.split_by_density(VISIT, 10, 6, by_lines=True)
    assert parts is not None and len(parts) == 3
    joined = [line for p in parts for line in p.text.split("\n")]
    assert [x for x in joined if x in FINDING_LINES] == FINDING_LINES  # nothing lost or doubled
    for part in parts[1:]:
        assert HEADING in part.context  # a dated heading that is itself a unit line
    # without by_lines the page is not dense: nothing to cut by segments
    assert xcall.split_by_density(VISIT, 10, 6) is None


async def test_a_truncated_imaging_pass_recovers_in_line_parts(db):
    """Production: whole page truncated, and a half still truncated. Halves
    hold 12-13 finding lines here; the model fits 10 at most."""
    model = Model(fits=10)
    out = await _extract(db, model)
    assert out["pages_not_assessed"] == [] and out["page_errors"] == 0
    diag = out["page_diagnostics"]["1:imaging"]
    assert diag["split"] and diag["split_trigger"] == "truncated"
    assert diag["split_mode"] == "density" and diag["chunks_called"] == 3
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert len(findings) == lx.MAX_FINDINGS_PER_PAGE  # the page cap still counts the rest
    assert out["dropped"] == {"findings:over_page_cap": len(FINDING_LINES) - 20}
    # an item of a later part names its examination from the Context heading
    assert all(i["verification"] == "machine" for i in findings), {
        r for i in findings for r in i["reasons"]
    }
    assert {i["derived"]["examination"]["key"] for i in findings} == {"CT|2031-01-09|"}
    assert all("Context:\n" in u for u in model.imaging_users[2:])


async def test_a_long_imaging_page_goes_as_parts_right_away(db):
    extra = [f"Uzol{chr(ord('A') + i)} bez zmeny." for i in range(10)]
    page = "\n".join([HEADING, *FINDING_LINES, *extra])
    assert xcall.count_text_lines(page) > lx.IMAGING_DENSITY.proactive_over
    model = Model(fits=10)
    out = await _extract(db, model, page)
    diag = out["page_diagnostics"]["1:imaging"]
    assert diag["split_trigger"] == "proactive" and diag["first_call"] is None
    assert out["pages_not_assessed"] == []
    assert all(u.startswith("Page 1, part") for u in model.imaging_users)
