"""The look of every Oncofiles / Zdravomat e-mail (#1262 phase 1).

One content model and one renderer for the text and the HTML part of a mail,
so both always say the same thing:

* tokens (the landing's palette and fonts, exact values);
* inline segments ``A`` (a link) and ``Code`` (an address), the welcome's
  numbered ``Step``;
* blocks ``_p`` (paragraph), ``_h`` (heading), ``_ul`` (list), ``_button``,
  ``_counts`` (label + number rows), ``_box`` (an address in a box),
  ``_steps``;
* ``render_parts(lang, subject, preheader, blocks, footer, logo=)`` → (text,
  html): table layout, inline styles only; the only remote resources are the
  ``mail_assets`` pictures on our own site.

Moved here unchanged from ``lifecycle_mail`` (phase 1: the five lifecycle
mails are byte for byte the same; locked by a golden test). Later phases put
the other mails on it. Stdlib only, no I/O.
"""

from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass

NAVY = "#000059"
CORAL = "#ff4646"
SLATE = "#475569"
MUTED = "#5b6b82"
RULE = "#e2e8f0"
PAGE = "#f8fafc"
WHITE = "#ffffff"
FONT_DISPLAY = "Outfit,'DM Sans',Arial,Helvetica,sans-serif"
FONT_TEXT = "'DM Sans',Arial,Helvetica,sans-serif"
FONT_NUM = "'IBM Plex Sans','DM Sans',Arial,Helvetica,sans-serif"
FONT_MONO = "Menlo,Consolas,'Courier New',monospace"


# ── content model ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class A:
    """An inline link."""

    label: str
    url: str


@dataclass(frozen=True)
class Code:
    """An inline address (bold, never broken by the client)."""

    text: str


def _p(*segs):
    return ("p", list(segs))


def _h(text: str):
    return ("h", text)


def _ul(*items):
    return ("ul", [list(i) if isinstance(i, (list, tuple)) else [i] for i in items])


def _button(label: str, url: str):
    return ("button", label, url)


def _counts(*rows):
    return ("counts", list(rows))


def _box(text: str):
    return ("box", text)


@dataclass(frozen=True)
class Step:
    """One numbered step of the welcome guide: a small picture from our own
    site (``mail_assets``, the same URL for everyone), its alt text in the
    mail's language and a link to the matching section of the website."""

    n: int
    title: str
    text: str
    image: str
    alt: str
    link_label: str
    link_url: str
    # example questions shown as a short list under the text (the chat step)
    examples: tuple[str, ...] = ()


def _steps(*steps: Step):
    return ("steps", list(steps))


# ── rendering ────────────────────────────────────────────────────────────────


def _esc(text) -> str:
    return _html.escape(str(text), quote=True)


def _seg_text(seg) -> str:
    if isinstance(seg, A):
        return seg.url if seg.label == seg.url else f"{seg.label} ({seg.url})"
    if isinstance(seg, Code):
        return seg.text
    return str(seg)


def _seg_html(seg, *, color: str = NAVY) -> str:
    if isinstance(seg, A):
        return (
            f'<a href="{_esc(seg.url)}" style="color:{color};text-decoration:underline;">'
            f"{_esc(seg.label)}</a>"
        )
    if isinstance(seg, Code):
        style = f"font-weight:700;color:{NAVY};overflow-wrap:anywhere;"
        return f'<span style="{style}">{_esc(seg.text)}</span>'
    return _esc(seg)


def _text_block(block) -> str:
    kind = block[0]
    if kind == "p":
        return "".join(_seg_text(s) for s in block[1])
    if kind == "h":
        return block[1].upper()
    if kind == "ul":
        return "\n".join("- " + "".join(_seg_text(s) for s in item) for item in block[1])
    if kind == "button":
        return f"{block[1]}: {block[2]}"
    if kind == "counts":
        return "\n".join(f"{label}: {n}" for label, n in block[1])
    if kind == "box":
        return "    " + block[1]
    if kind == "steps":
        return "\n\n".join(
            f"{s.n}. {s.title}\n   {s.text}\n"
            + "".join(f"   - {q}\n" for q in s.examples)
            + f"   {s.link_label}: {s.link_url}"
            for s in block[1]
        )
    raise ValueError(kind)


def _html_block(block, *, gap: str = "16px") -> str:
    kind = block[0]
    if kind == "p":
        body = "".join(_seg_html(s) for s in block[1])
        return f'<p style="margin:0 0 {gap};">{body}</p>'
    if kind == "h":
        return (
            f'<h2 style="margin:28px 0 8px;font-family:{FONT_DISPLAY};font-size:19px;'
            f'line-height:1.3;font-weight:700;color:{NAVY};">{_esc(block[1])}</h2>'
        )
    if kind == "ul":
        items = "".join(
            '<li style="margin:0 0 8px;">' + "".join(_seg_html(s) for s in item) + "</li>"
            for item in block[1]
        )
        return f'<ul style="margin:0 0 16px;padding:0 0 0 20px;">{items}</ul>'
    if kind == "button":
        return (
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
            'style="margin:4px 0 20px;"><tr>'
            f'<td bgcolor="{CORAL}" style="background-color:{CORAL};border-radius:8px;">'
            f'<a href="{_esc(block[2])}" style="display:inline-block;padding:13px 24px;'
            f"font-family:{FONT_TEXT};font-size:16px;font-weight:700;line-height:1.2;"
            f'color:{NAVY};text-decoration:none;border-radius:8px;">{_esc(block[1])}</a>'
            "</td></tr></table>"
        )
    if kind == "counts":
        rows = "".join(
            "<tr>"
            f'<td style="padding:10px 0;border-bottom:1px solid {RULE};color:{SLATE};">'
            f"{_esc(label)}</td>"
            f'<td align="right" style="padding:10px 0 10px 16px;border-bottom:1px solid {RULE};'
            f"font-family:{FONT_NUM};font-size:20px;font-weight:700;color:{NAVY};"
            f'white-space:nowrap;">{int(n)}</td>'
            "</tr>"
            for label, n in block[1]
        )
        return (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:4px 0 20px;border-collapse:collapse;">{rows}</table>'
        )
    if kind == "box":
        return (
            f'<p style="margin:0 0 16px;padding:12px 16px;background-color:{PAGE};'
            f"border:1px solid {RULE};border-radius:8px;font-family:{FONT_MONO};font-size:16px;"
            f'font-weight:700;color:{NAVY};overflow-wrap:anywhere;">{_esc(block[1])}</p>'
        )
    if kind == "steps":
        return "\n".join(_html_step(s) for s in block[1])
    raise ValueError(kind)


def _html_step(s: Step) -> str:
    """One step: number + title, the picture (linked, full width up to 520 px,
    alt text styled so the mail reads fine with images blocked), text, link."""
    from oncofiles import mail_assets

    badge = (
        f"display:inline-block;width:28px;height:28px;line-height:28px;border-radius:14px;"
        f"background-color:{CORAL};color:{NAVY};font-family:{FONT_NUM};font-size:15px;"
        "font-weight:700;text-align:center;"
    )
    title = (
        f"font-family:{FONT_DISPLAY};font-size:17px;line-height:1.3;font-weight:700;"
        f"color:{NAVY};padding-left:10px;"
    )
    img = (
        f"display:block;width:100%;max-width:{mail_assets.WIDTH}px;height:auto;border:1px solid "
        f"{RULE};border-radius:8px;font-family:{FONT_TEXT};font-size:14px;line-height:1.4;"
        f"color:{SLATE};background-color:{PAGE};"
    )
    examples = (
        '<ul style="margin:0 0 8px;padding:0 0 0 20px;">'
        + "".join(f'<li style="margin:0 0 4px;">{_esc(q)}</li>' for q in s.examples)
        + "</ul>"
        if s.examples
        else ""
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:0 0 24px;">'
        '<tr><td style="padding:0 0 10px;">'
        f'<span style="{badge}">{int(s.n)}</span><span style="{title}">{_esc(s.title)}</span>'
        "</td></tr>"
        '<tr><td style="padding:0 0 10px;">'
        f'<a href="{_esc(s.link_url)}" style="text-decoration:none;">'
        f'<img src="{_esc(s.image)}" width="{mail_assets.WIDTH}" alt="{_esc(s.alt)}" '
        f'style="{img}"></a>'
        "</td></tr>"
        f'<tr><td><p style="margin:0 0 6px;">{_esc(s.text)}</p>{examples}'
        f'<a href="{_esc(s.link_url)}" style="color:{NAVY};text-decoration:underline;'
        f'font-weight:700;">{_esc(s.link_label)}</a></td></tr>'
        "</table>"
    )


def _tag(name: str, style: str, **attrs: str) -> str:
    """An opening tag with presentation attributes and an inline style."""
    extra = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<{name}{extra} style="{style}">'


_TABLE = {"role": "presentation", "cellpadding": "0", "cellspacing": "0", "border": "0"}


def _logo_html(logo: str, logo_img: tuple[str, int, int] | None, style: str) -> str:
    """The header wordmark: the picture when given (alt = the same text, styled
    like the text mark for a client that blocks images), else the text."""
    if logo_img is None:
        return _tag("span", style) + logo + _tag("span", f"color:{CORAL};") + ".</span></span>"
    src, width, height = logo_img
    return (
        f'<img src="{_esc(src)}" alt="{_esc(logo)}." width="{width}" height="{height}" '
        f'style="display:block;border:0;outline:none;text-decoration:none;{style}">'
    )


def _html_page(
    lang: str,
    subject: str,
    preheader: str,
    blocks: list,
    footer: list,
    *,
    logo: str,
    logo_img: tuple[str, int, int] | None = None,
) -> str:
    """The HTML part: table layout, inline styles only. The only remote
    resources are the welcome's step pictures from our own site
    (``mail_assets``, fixed allowlist, no per-recipient URL)."""
    body = "\n".join(_html_block(b) for b in blocks)
    foot = "\n".join(_html_block(b, gap="8px") for b in footer)
    logo_style = (
        f"font-family:{FONT_DISPLAY};font-size:28px;font-weight:700;line-height:1;"
        f"letter-spacing:-0.5px;color:{WHITE};"
    )
    card_style = (
        f"width:100%;max-width:600px;background-color:{WHITE};"
        f"border:1px solid {RULE};border-radius:12px;"
    )
    head_style = f"background-color:{NAVY};padding:22px 28px;border-radius:12px 12px 0 0;"
    body_style = (
        f"padding:28px 28px 12px;font-family:{FONT_TEXT};font-size:16px;"
        f"line-height:1.6;color:{SLATE};"
    )
    foot_style = (
        f"padding:18px 28px 22px;border-top:1px solid {RULE};font-family:{FONT_TEXT};"
        f"font-size:13px;line-height:1.5;color:{MUTED};"
    )
    hidden = f"display:none;max-height:0;overflow:hidden;opacity:0;color:{PAGE};"
    parts = [
        "<!DOCTYPE html>",
        f'<html lang="{lang}">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="color-scheme" content="light dark">',
        '<meta name="supported-color-schemes" content="light dark">',
        f"<title>{_esc(subject)}</title>",
        "</head>",
        _tag("body", f"margin:0;padding:0;background-color:{PAGE};"),
        _tag("div", hidden) + _esc(preheader) + "</div>",
        _tag("table", f"background-color:{PAGE};", width="100%", bgcolor=PAGE, **_TABLE),
        "<tr>" + _tag("td", "padding:24px 12px;", align="center"),
        _tag("table", card_style, width="600", bgcolor=WHITE, **_TABLE),
        "<tr>" + _tag("td", head_style, bgcolor=NAVY),
        _logo_html(logo, logo_img, logo_style),
        "</td></tr>",
        "<tr>" + _tag("td", body_style),
        body,
        "</td></tr>",
        "<tr>" + _tag("td", foot_style),
        foot,
        "</td></tr>",
        "</table>",
        "</td></tr>",
        "</table>",
        "</body>",
        "</html>",
    ]
    return "\n".join(parts) + "\n"


def render_parts(
    lang: str,
    subject: str,
    preheader: str,
    blocks: list,
    footer: list,
    *,
    logo: str,
    logo_img: tuple[str, int, int] | None = None,
) -> tuple[str, str]:
    """(text, html) of one mail from its blocks and footer blocks."""
    text = "\n\n".join(_text_block(b) for b in blocks)
    text += "\n\n-- \n" + "\n".join(_text_block(b) for b in footer) + "\n"
    return text, _html_page(lang, subject, preheader, blocks, footer, logo=logo, logo_img=logo_img)


# ── the plain-text mails in the same look (#1262 phase 2) ────────────────────

_URL = re.compile(r"https://[^\s<>\"']+")
_LIST_ITEM = re.compile(r"^\s*- ")


def _segments(line: str) -> list:
    """A line as text and links: every https URL becomes a link to itself
    (trailing punctuation stays text)."""
    segs: list = []
    pos = 0
    for m in _URL.finditer(line):
        url = m.group(0).rstrip(".,;:)")
        if m.start() > pos:
            segs.append(line[pos : m.start()])
        segs.append(A(url, url))
        pos = m.start() + len(url)
    if pos < len(line):
        segs.append(line[pos:])
    return segs or [line]


def blocks_from_text(body: str, brand: str) -> tuple[list, list]:
    """(blocks, footer) of a plain-text body: one paragraph per line, the
    ``- `` lines of a block as one list, the closing brand line as the
    footer. Only what the text says: nothing is added or left out."""
    paragraphs = [p for p in body.strip().split("\n\n") if p.strip()]
    footer: list = []
    if paragraphs and paragraphs[-1].strip() == brand:
        footer = [_p(paragraphs.pop().strip())]
    blocks: list = []
    for para in paragraphs:
        items: list = []
        for line in para.split("\n"):
            if _LIST_ITEM.match(line):
                items.append(_segments(_LIST_ITEM.sub("", line, count=1)))
                continue
            if items:
                blocks.append(_ul(*items))
                items = []
            if line.strip():
                blocks.append(_p(*_segments(line.strip())))
        if items:
            blocks.append(_ul(*items))
    return blocks, footer


def plain_mail_html(lang: str, subject: str, body: str) -> str:
    """The HTML part of a plain-text mail (receipts, welcome@ replies, trial
    mails): the same words as ``body`` in the landing look with the wordmark.
    Never for the quarantine notice, which stays text/plain (#950)."""
    from oncofiles import mail_assets

    lang = "sk" if lang == "sk" else "en"
    brand = "Zdravomat" if lang == "sk" else "Oncofiles"
    blocks, footer = blocks_from_text(body, brand)
    preheader = next(
        (
            _text_block(b)
            for b in blocks
            if b[0] == "p" and not _text_block(b).rstrip().endswith(",")
        ),
        subject,
    )  # the first sentence after the greeting
    return _html_page(
        lang,
        subject,
        preheader,
        blocks,
        footer,
        logo=brand.lower(),
        logo_img=mail_assets.logo(lang),
    )
