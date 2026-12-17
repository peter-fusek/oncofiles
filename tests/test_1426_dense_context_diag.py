"""#1426: density chunks report what their Context carried and left out.

Counts only; the request a chunk sends is unchanged. Invented data, 2027.
"""

from oncofiles.curated import llm_extract_call as lec


def _page(header: str) -> str:
    rows = [f"HGB{i} {120 + i} g/l; PLT{i} {200 + i} G/l" for i in range(20)]
    return "\n".join([header, *rows])


def test_short_multi_date_header_is_carried_and_counted():
    chunks = lec.split_by_density(_page("Parameter 3.5.2027 4.5.2027 5.5.2027"))
    assert chunks and len(chunks) > 1
    later = chunks[1]
    assert "Parameter 3.5.2027 4.5.2027 5.5.2027" in later.context
    diag = lec.context_diag(later)
    assert diag["context_multi_date"] == 1
    assert diag["context_dropped_long"] == 0
    assert diag["context_cut"] == 0


def test_long_header_is_counted_as_dropped():
    cols = " | ".join(f"{d}.5.2027 07:{d:02d}" for d in range(1, 15))
    header = f"| Parameter | {cols} |"
    assert len(header) > 200
    chunks = lec.split_by_density(_page(header))
    later = chunks[1]
    assert header not in later.context
    diag = lec.context_diag(later)
    assert diag["context_dropped_long"] == 1
    assert diag["context_dropped_long_multi_date"] == 1
    assert diag["context_multi_date"] == 0


def test_request_text_is_unchanged_by_the_diagnostics():
    chunks = lec.split_by_density(_page("Parameter 3.5.2027 4.5.2027"))
    c = chunks[1]
    plain = lec.DenseChunk(text=c.text, context=c.context, lines=c.lines, segments=c.segments)
    assert lec.dense_chunk_user(1, 2, len(chunks), c) == lec.dense_chunk_user(
        1, 2, len(chunks), plain
    )


def test_cut_context_lines_are_counted():
    heads = [f"Odber {d}.6.2027:" for d in range(1, 12)]
    rows = [f"HGB{i} {120 + i} g/l; PLT{i} {200 + i} G/l" for i in range(8)]
    text = "\n".join(h + "\n" + r for h, r in zip(heads, rows * 2, strict=False))
    text += "\n" + "\n".join(rows * 3)
    chunks = lec.split_by_density(text)
    last = chunks[-1]
    assert len(last.context) == 8
    assert lec.context_diag(last)["context_cut"] > 0
