"""inbound_body.reduce_body: the quarantine card's mail text (#1126; rules of #976).

Invented text only.
"""

from __future__ import annotations

from oncofiles import inbound_body


def test_plain_text_is_preferred_over_html():
    assert inbound_body.reduce_body("Dobry den, posielam nalez.", "<p>Iny text</p>") == (
        "Dobry den, posielam nalez."
    )


def test_blank_plain_text_falls_back_to_html():
    assert inbound_body.reduce_body("   ", "<p>Text z HTML</p>") == "Text z HTML"


def test_html_script_style_head_dropped_tags_stripped_entities_unescaped():
    html = (
        "<html><head><title>Predmet</title><meta name='x' content='y'></head><body>"
        "<script>alert('x')</script><style>p { color: red }</style>"
        "<p class='c'>A &amp; B&nbsp;C &#269;</p>"
        "<a href='https://example.invalid/track'>odkaz</a></body></html>"
    )
    out = inbound_body.reduce_body(None, html)
    assert out == "A & B C č\nodkaz"
    for leftover in ("<", ">", "alert", "color", "Predmet", "example.invalid", "&amp;"):
        assert leftover not in out


def test_whitespace_collapsed_and_control_characters_removed():
    text = "a  \t b\x00\x07c\r\n\r\n\r\n\r\nd​e"
    assert inbound_body.reduce_body(text, None) == "a bc\n\nde"


def test_output_capped_at_a_character_boundary_with_marker():
    out = inbound_body.reduce_body("a" + "č" * 10_000, None)
    raw = out.encode("utf-8")
    assert len(raw) <= inbound_body.BODY_MAX_BYTES
    assert out.endswith(inbound_body.TRUNCATED_MARKER)
    raw.decode("utf-8")  # a valid UTF-8 string, no half letter
    body = out[: -len(inbound_body.TRUNCATED_MARKER)]
    assert set(body[1:]) == {"č"}


def test_short_text_is_not_marked():
    out = inbound_body.reduce_body("Kratky text 2031", None)
    assert out == "Kratky text 2031"
    assert not out.endswith(inbound_body.TRUNCATED_MARKER)


def test_input_over_the_input_cap_does_not_raise():
    big = "x" * (inbound_body.INPUT_MAX_CHARS + 50_000)
    out_text = inbound_body.reduce_body(big, None)
    out_html = inbound_body.reduce_body(None, "<p>" + big + "</p>")
    for out in (out_text, out_html):
        assert len(out.encode("utf-8")) <= inbound_body.BODY_MAX_BYTES
        assert out.endswith(inbound_body.TRUNCATED_MARKER)


def test_empty_or_none_gives_empty_string():
    assert inbound_body.reduce_body(None, None) == ""
    assert inbound_body.reduce_body("", "") == ""
    assert inbound_body.reduce_body("  ", "  ") == ""
    assert inbound_body.reduce_body(None, "<script>only()</script>") == ""
