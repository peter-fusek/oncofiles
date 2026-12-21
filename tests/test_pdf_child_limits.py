"""The isolated PDF child's memory limits follow the container's cgroup limit,
and rendered pages come back in budgeted answers, so a long normal scan never
meets the output cap."""

from __future__ import annotations

import io
import json
import os
import resource
import subprocess
import sys
import warnings

import pymupdf
import pytest

from oncofiles import cgroup_memory
from oncofiles.curated import extract, pdf_child

MIB = 1024 * 1024
GIB = 1024 * MIB
TWO_GIB = GIB + GIB
FOUR_GIB = TWO_GIB + TWO_GIB
TWELFTH = pdf_child.OUTPUT_DIVISOR


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setenv(pdf_child.ISOLATION_ENV, "on")


def _scan_pdf(pages: int, *, side: int = 0) -> bytes:
    """A4 pages, each covered by its own noise image (a hard-to-compress
    colour scan); ``side`` = image pixels per edge (0: plain text pages)."""
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()  # A4
        if side:
            pix = pymupdf.Pixmap(pymupdf.csRGB, side, side, os.urandom(side * side * 3), False)
            page.insert_image(page.rect, pixmap=pix)
        else:
            page.insert_text((72, 72), f"Invented page {index}")
    data = doc.tobytes(deflate=True)
    doc.close()
    return data


# ── derived values ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("limit", "address_space", "output"),
    [
        (TWO_GIB, GIB, TWO_GIB // TWELFTH),  # production today
        (3 * GIB, 1536 * MIB, 256 * MIB),
        (FOUR_GIB, TWO_GIB, FOUR_GIB // TWELFTH),
        (6FOUR_GIB, 3 * GIB, 384 * MIB),  # never above the old fixed values
        (1 * GIB, 768 * MIB, 1 * GIB // 12),  # the floor: enough to start and render
        (256 * MIB, 768 * MIB, 32 * MIB),
        (None, 1536 * MIB, 160 * MIB),  # no cgroup limit readable
        (0, 1536 * MIB, 160 * MIB),
    ],
)
def test_limits_follow_the_container_memory_limit(limit, address_space, output):
    assert pdf_child.limits(limit) == (address_space, output)


def test_limits_never_leave_their_bounds():
    for limit in (1, 100 * MIB, GIB, TWO_GIB, 8 * GIB, 102FOUR_GIB):
        address_space, output = pdf_child.limits(limit)
        assert pdf_child.AS_LIMIT_FLOOR <= address_space <= pdf_child.AS_LIMIT_MAX
        assert pdf_child.OUTPUT_FLOOR <= output <= pdf_child.OUTPUT_MAX
    address_space, output = pdf_child.limits(TWO_GIB)
    # the child and three copies of one answer stay inside such a container
    assert address_space + output + output + output < TWO_GIB


def test_the_limit_is_read_from_the_cgroup_at_call_time(monkeypatch):
    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", lambda: TWO_GIB)
    assert pdf_child.current_limits() == pdf_child.limits(TWO_GIB)
    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", lambda: FOUR_GIB)
    assert pdf_child.current_limits() == pdf_child.limits(FOUR_GIB)
    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", lambda: None)
    assert pdf_child.current_limits() == (pdf_child.AS_LIMIT_DEFAULT, pdf_child.OUTPUT_DEFAULT)

    def _broken():
        raise OSError("synthetic")

    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", _broken)
    assert pdf_child.current_limits() == (pdf_child.AS_LIMIT_DEFAULT, pdf_child.OUTPUT_DEFAULT)


def test_the_reader_has_one_home_and_stays_import_light():
    from oncofiles import memory_check_loop

    assert memory_check_loop.cgroup_limit_bytes is cgroup_memory.cgroup_limit_bytes
    source = __import__("pathlib").Path(cgroup_memory.__file__).read_text(encoding="utf-8")
    assert "import oncofiles" not in source and "from oncofiles" not in source


def test_the_child_gets_both_limits_from_the_parent(isolated, monkeypatch):
    seen = {}
    real = subprocess.Popen

    def _spy(argv, **kw):
        seen["argv"] = argv
        return real(argv, **kw)

    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", lambda: TWO_GIB)
    monkeypatch.setattr(subprocess, "Popen", _spy)
    assert pdf_child.run("count", _scan_pdf(2))["pages"] == 2
    assert seen["argv"][-1] == str(1 * GIB)


def test_the_child_clamps_what_it_is_given(monkeypatch):
    set_to = []
    monkeypatch.setattr(resource, "setrlimit", lambda which, pair: set_to.append((which, pair)))
    for asked, used in (
        (1, pdf_child.AS_LIMIT_FLOOR),
        (GIB, GIB),
        (99 * GIB, pdf_child.AS_LIMIT_MAX),
    ):
        set_to.clear()
        pdf_child._limits(asked)
        assert (resource.RLIMIT_AS, (used, used)) in set_to


def test_the_child_uses_the_cap_of_its_header(monkeypatch):
    def _answer(cap):
        class _Stdin:
            buffer = io.BytesIO(
                json.dumps({"op": "render", "cap": cap}).encode() + b"\n" + _scan_pdf(2)
            )

        written = io.StringIO()
        monkeypatch.setattr(sys, "stdin", _Stdin)
        monkeypatch.setattr(sys, "stdout", written)
        monkeypatch.setattr(sys, "argv", ["pdf_child", "not a number"])
        monkeypatch.setattr(pdf_child, "_limits", lambda *_a: None)
        assert pdf_child.main() == 0
        return json.loads(written.getvalue())

    assert _answer(200) == {"error": "output_too_large"}
    assert len(_answer(50 * MIB)["pngs"]) == 2
    assert len(_answer(None)["pngs"]) == 2  # no cap in the header: the default


# ── pages in budgeted answers ────────────────────────────────────────────────


def _spy_calls(monkeypatch):
    calls = []
    real = pdf_child.run

    def _run(op, content, **kw):
        calls.append((op, kw.get("start")))
        return real(op, content, **kw)

    monkeypatch.setattr(pdf_child, "run", _run)
    return calls


def test_a_long_scan_is_rendered_in_several_answers_with_the_same_result(isolated, monkeypatch):
    pages = len("sixteen")
    data = _scan_pdf(pages)
    whole = pdf_child.render(data)  # today's budget: one answer
    assert [len(whole[key]) for key in ("pngs", "hints", "blanks")] == [pages] * len("abc")

    calls = _spy_calls(monkeypatch)
    two_pages = len(whole["pngs"][0]) + 1
    monkeypatch.setattr(pdf_child, "page_budget", lambda cap: two_pages)
    chunked = pdf_child.render(data)
    assert chunked == whole  # same pages, hints and blank flags, in order
    assert calls == [("render", start) for start in range(0, pages, len("ab"))]
    # and the ingest caller sees exactly what the in-process render gives
    pages, hints, blanks = extract._pdf_render(data)
    assert pages == extract._render_pdf_pages(data) == whole["pngs"]
    assert blanks == extract._pdf_blanks(data) and len(hints) == pages


def test_view_pages_come_in_several_answers_too(isolated, monkeypatch):
    data = _scan_pdf(pdf_child.VIEW_MAX_PAGES + 3)
    whole, total = pdf_child.page_jpegs(data)
    assert total == pdf_child.VIEW_MAX_PAGES + 3 and len(whole) == pdf_child.VIEW_MAX_PAGES
    calls = _spy_calls(monkeypatch)
    monkeypatch.setattr(pdf_child, "page_budget", lambda cap: 1)  # one page per answer
    chunked, total = pdf_child.page_jpegs(data)
    assert chunked == whole and total == pdf_child.VIEW_MAX_PAGES + 3
    assert [start for _, start in calls] == list(range(pdf_child.VIEW_MAX_PAGES))


def test_noise_scan_pages_fit_a_small_containers_cap(isolated, monkeypatch):
    """Hard-to-compress A4 colour pages at the ingest dpi under the SMALLEST
    cap (32 MiB): several answers, none refused."""
    monkeypatch.setattr(cgroup_memory, "cgroup_limit_bytes", lambda: 256 * MIB)
    assert pdf_child.current_limits()[1] == pdf_child.OUTPUT_FLOOR
    calls = _spy_calls(monkeypatch)
    out = pdf_child.render(_scan_pdf(9, side=900))
    assert len(out["pngs"]) == 9 and len(calls) >= 3
    assert sum(map(len, out["pngs"])) > pdf_child.OUTPUT_FLOOR  # more than one answer may hold


def test_a_refusal_in_a_later_answer_refuses_the_document(isolated, monkeypatch):
    real = pdf_child.run

    def _run(op, content, **kw):
        if kw.get("start"):
            raise pdf_child.IsolatedRenderError("timeout")
        return real(op, content, **kw)

    monkeypatch.setattr(pdf_child, "run", _run)
    monkeypatch.setattr(pdf_child, "page_budget", lambda cap: 1)
    out = extract._pdf_render(_scan_pdf(3))
    assert isinstance(out, extract.Extraction) and out.error == "pdf_render_timeout"


def test_in_process_render_takes_the_same_path(monkeypatch):
    assert not pdf_child.enabled()
    monkeypatch.setattr(pdf_child, "page_budget", lambda cap: 1)
    data = _scan_pdf(3)
    assert pdf_child.render(data)["pngs"] == extract._render_pdf_pages(data)


def test_more_pages_than_the_vision_limit_is_still_no_pages(isolated):
    assert pdf_child.render(_scan_pdf(extract.MAX_VISION_PAGES + 1))["pngs"] == []


# ── the address-space floor, measured where it is enforced ───────────────────


def _renders_under(address_space: int, data: bytes) -> bool:
    def _limit():
        resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))

    header = json.dumps({"op": "render", "cap": pdf_child.OUTPUT_MAX}).encode() + b"\n"
    proc = subprocess.run(  # noqa: S603 - our own module
        [sys.executable, "-m", "oncofiles.curated.pdf_child", str(pdf_child.AS_LIMIT_FLOOR)],
        input=header + data,
        capture_output=True,
        env=pdf_child.child_env(),
        preexec_fn=_limit,  # noqa: PLW1509 - a hard limit the child cannot raise
        check=False,
        timeout=120,
    )
    try:
        return proc.returncode == 0 and len(json.loads(proc.stdout).get("pngs") or []) > 0
    except ValueError:
        return False


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS is enforced on Linux only")
def test_the_floor_leaves_room_to_render_normal_scan_pages():
    """RLIMIT_AS counts virtual memory. Five hard-to-compress A4 colour pages
    at the ingest dpi must render under HALF the floor; the smallest limit
    that works is reported as a warning (CI log) so the floor can be checked."""
    data = _scan_pdf(5, side=1200)
    assert _renders_under(pdf_child.AS_LIMIT_FLOOR, data)
    low, high = 32 * MIB, pdf_child.AS_LIMIT_FLOOR  # low fails (or is unknown), high works
    while high - low > 16 * MIB:
        middle = (low + high) // 2
        if _renders_under(middle, data):
            high = middle
        else:
            low = middle
    warnings.warn(
        f"pdf_child: smallest RLIMIT_AS that renders five A4 scan pages: {high // MIB} MiB "
        f"(floor {pdf_child.AS_LIMIT_FLOOR // MIB} MiB)",
        stacklevel=1,
    )
    assert high <= pdf_child.AS_LIMIT_FLOOR // 2, f"measured minimum {high // MIB} MiB"
