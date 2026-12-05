"""Render the lifecycle-mail step images from our own public pages.

Dev tool only, never an app dependency (the installed Chrome is used):

    SK_SITE_URL=https://zdravomat.sk MCP_PORT=8765 MCP_BEARER_TOKEN=x \
        MCP_TRANSPORT=streamable-http uv run oncofiles-mcp &
    uv run --no-project --with playwright python scripts/mail_images/render.py \
        --port 8765 --out src/oncofiles/mail_assets

The Slovak pictures come from the Slovak site host (``zdravomat.localhost``,
a development name of ``site_lang``), the English ones from ``127.0.0.1``, so
each shows its own brand. Every picture is a crop of the landing page or the
dashboard sign-in, which show the INVENTED demo patient only, never a real
document. One JPEG per step and language, 520 px wide, at most ~640 px tall,
compressed; ``mail_assets.MAIL_IMAGES`` is the allowlist that serves them.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright

# (file stem, page path, CSS selector, max height in px, selectors hidden first)
SHOTS = (
    ("step-signin", "/dashboard", "#auth-gate", 330, ("#auth-error",)),
    ("step-folder", "/", "#folder .folder-shot", 400, ()),
    ("step-values", "/", "#provenance .prov .app", 420, ()),
    ("step-ask", "/", "#ask .chats", 560, ()),
)
WIDTH = 520


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    hosts = {"sk": f"http://zdravomat.localhost:{args.port}", "en": f"http://127.0.0.1:{args.port}"}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for lang, base in hosts.items():
            ctx = browser.new_context(
                viewport={"width": WIDTH, "height": 1600},
                device_scale_factor=1,
                reduced_motion="reduce",
                bypass_csp=True,  # the injected style below (render only)
                locale="sk-SK" if lang == "sk" else "en-GB",
            )
            page = ctx.new_page()
            for stem, path, selector, max_h, hide in SHOTS:
                # the dashboard lives on the English host only (?lang picks the language)
                url = (
                    f"{hosts['en']}/dashboard?lang={lang}" if path == "/dashboard" else base + path
                )
                page.goto(url, wait_until="networkidle")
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
                    path=str(target), type="jpeg", quality=70, clip=clip, animations="disabled"
                )
                print(target.name, target.stat().st_size)
            ctx.close()
        browser.close()


if __name__ == "__main__":
    main()
