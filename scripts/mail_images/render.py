"""Render the lifecycle-mail step images from our own public pages.

Dev tool only, never an app dependency (the installed Chrome is used):

    SK_SITE_URL=https://zdravomat.sk MCP_PORT=8765 MCP_BEARER_TOKEN=x \
        MCP_TRANSPORT=streamable-http uv run oncofiles-mcp &
    uv run --no-project --with playwright python scripts/mail_images/render.py \
        --port 8765 --out src/oncofiles/mail_images [--only step-chat]

The Slovak pictures come from the Slovak site host (``zdravomat.localhost``,
a development name of ``site_lang``), the English ones from ``127.0.0.1``, so
each shows its own brand. Every picture is a crop of a public subpage
(``/how-it-works``, ``/ask``; the home page keeps only teasers since the
landing-v2 split, unslop U-142) or the dashboard sign-in, or the dashboard
chat of ``/demo`` answering its first scripted question; all of them show
the INVENTED demo patient only, never a real document. One JPEG per step and
language, drawn at twice the size the mail shows (``SCALE``: 1040 px wide for
a 520 px slot, sharp on high-density screens), at most ~1280 px tall,
quality ``QUALITY``; ``mail_assets.MAIL_IMAGES`` is the allowlist that serves
them.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

# (file stem, page path, CSS selector, max height in px, selectors hidden first)
SHOTS = (
    ("step-signin", "/dashboard", "#auth-gate", 346, ("#auth-error",)),
    ("step-folder", "/how-it-works", "#folder .folder-shot", 400, ()),
    ("step-values", "/how-it-works", "#provenance .prov .app", 440, ("header", ".sticky-cta")),
    ("step-ask", "/ask", "#ask .mock-pair", 560, ("header", ".sticky-cta")),
    # the dashboard chat of /demo after its first scripted question (answer,
    # citation chips, disclaimer); the saved-conversation list and the trace
    # toggle are hidden so the crop shows one question and its answer
    ("step-chat", "/demo", "#chat-card", 600, ("#chat-convs", ".chat-trace-toggle")),
)
# the Slovak site serves the subpages under their Slovak slugs (site_lang.PAGES)
SK_PATHS = {"/how-it-works": "/ako-to-funguje", "/ask": "/pytajte-sa"}
WIDTH = 520
SCALE = 2  # device pixels per CSS pixel: retina-sharp pictures
QUALITY = 82


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", action="append", help="render only these stems (repeatable)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    hosts = {"sk": f"http://zdravomat.localhost:{args.port}", "en": f"http://127.0.0.1:{args.port}"}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for lang, base in hosts.items():
            ctx = browser.new_context(
                viewport={"width": WIDTH, "height": 1600},
                device_scale_factor=SCALE,
                reduced_motion="reduce",
                bypass_csp=True,  # the injected style below (render only)
                locale="sk-SK" if lang == "sk" else "en-GB",
            )
            page = ctx.new_page()
            for stem, path, selector, max_h, hide in SHOTS:
                if args.only and stem not in args.only:
                    continue
                # the dashboard (and its /demo twin) lives on the English host
                # only (?lang picks the language)
                url = (
                    f"{hosts['en']}{path}?lang={lang}"
                    if path in ("/dashboard", "/demo")
                    else base + (SK_PATHS.get(path, path) if lang == "sk" else path)
                )
                # the dashboard keeps polling and loads Google's sign-in script: wait for
                # the load event plus a moment, not for an idle network
                page.goto(url, wait_until="load")
                page.wait_for_timeout(1500)
                if path == "/demo":
                    # ask the first suggested question: the demo answers from its
                    # scripted set in the page (reduced motion: at once), no request
                    page.locator("#chat-suggestions .chat-chip").first.click()
                    page.wait_for_selector("#chat-log .chat-assistant .chat-disclaimer")
                page.evaluate(
                    "(hide) => { const g = document.getElementById('auth-gate');"
                    " if (g) g.style.display = 'block';"
                    " for (const s of hide) for (const e of document.querySelectorAll(s))"
                    " e.style.display = 'none'; }",
                    list(hide),
                )
                if path == "/dashboard":
                    # no Google client id offline: draw the sign-in button the
                    # Google library would show, and drop the decorative circles
                    page.evaluate(
                        "(lang) => {"
                        " const s = document.createElement('style');"
                        " s.textContent = '.auth-gate::before,.auth-gate::after,.circle,"
                        ".gate-body::before,.gate-body::after{display:none!important}"
                        " .mock-g{display:inline-flex;align-items:center;gap:10px;"
                        "background:#fff;color:#1f1f1f;border-radius:20px;padding:10px 18px;"
                        "font:500 15px Arial,sans-serif;margin:8px 0 14px}"
                        " .mock-g b{color:#4285f4;font:700 18px Arial,sans-serif}';"
                        " document.head.appendChild(s);"
                        " const b = document.getElementById('g_id_signin');"
                        " if (b) { b.innerHTML = ''; const m = document.createElement('span');"
                        " m.className = 'mock-g'; const g = document.createElement('b');"
                        " g.textContent = 'G'; m.appendChild(g);"
                        " m.appendChild(document.createTextNode(lang === 'sk' ?"
                        " 'Prihlásiť sa cez Google' : 'Sign in with Google'));"
                        " b.appendChild(m); } }",
                        lang,
                    )
                page.evaluate("() => document.fonts.ready")
                el = page.locator(selector).first
                el.scroll_into_view_if_needed()
                box = el.bounding_box()
                clip = {
                    "x": box["x"],
                    "y": box["y"],
                    "width": min(box["width"], WIDTH),
                    "height": min(box["height"], max_h),
                }
                target = out / f"{stem}-{lang}.jpg"
                page.screenshot(
                    path=str(target), type="jpeg", quality=QUALITY, clip=clip, animations="disabled"
                )
                print(target.name, target.stat().st_size)
            ctx.close()
        browser.close()


if __name__ == "__main__":
    main()
