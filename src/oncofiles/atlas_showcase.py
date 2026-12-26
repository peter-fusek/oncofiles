"""The "movement atlas" showcase (#830): Oncofiles is not only for oncology.

Three public things live here, all static (no DB, no model, no Drive):

* the hosted interactive atlas (``/movement-atlas`` + its assets in
  ``src/oncofiles/atlas/``): a three.js page a Claude session built from the
  orthopaedic documents of the Oncofiles author, read through the MCP connector;
* the use-case page in Slovak (``/pouzitie/pohybovy-atlas``) and English
  (``/use-cases/movement-atlas``), path-based like ``/onkologia`` + ``/oncology``;
* the two small videos and posters the landing section ``#atlas`` plays
  (script-driven there: starts when visible, from ``VIDEO_START_SECONDS``;
  the script lives in ``landing.html``). The use-case pages never start the
  video by themselves; ``_START_SCRIPT`` only moves the first play to the
  same start point.

Privacy: this is the author's own health data, published by his decision
(2026-11-15), and every page says so. It is kept apart from the invented demo
patient. Nothing here may name a doctor or an institution, link a document, or
carry a birth number, address or insurer code (``tests/test_atlas_showcase.py``).
The source documents are listed by type and date only.

Claims: the model is schematic and built from report text, the exercises are
common examples for a physiotherapist to review. Never "diagnostic",
"photorealistic" or "clinically validated".
"""

from __future__ import annotations

import json
from pathlib import Path

from starlette.responses import FileResponse, Response

ATLAS_DIR = Path(__file__).parent / "atlas"

ATLAS_PATH = "/movement-atlas"
USE_CASE_PATHS = {"sk": "/pouzitie/pohybovy-atlas", "en": "/use-cases/movement-atlas"}
SITE = "https://oncofiles.com"
VIDEO_SECONDS = 82
VIDEO_SIDE_PX = 1080
# Where the video starts on its first play: the rotating model with muscles,
# not the 3-second intro card. The `poster-{lang}-start.jpg` files are this
# frame, so the <video> does not jump when it starts. The intro-card posters
# (`poster-{lang}.jpg`) stay as JSON-LD thumbnails; the link previews use the
# 1200x630 cards `og-{lang}.jpg` (scripts/atlas_video/og.py).
VIDEO_START_SECONDS = 12
PUBLISHED = "2026-11-15"
# VideoObject.uploadDate must be a full ISO 8601 datetime WITH a timezone
# (Search Console: "missing a timezone" / "invalid datetime value").
UPLOAD_DATETIME = f"{PUBLISHED}T12:00:00+01:00"
# Cache buster for the videos and posters (served with a month of max-age):
# bump it whenever scripts/atlas_video/render.py replaces them, so returning
# visitors and link-preview crawlers fetch the new files. 2 = realistic
# re-render of 2026-11-22.
MEDIA_VERSION = "2"
MEDIA_QUERY = f"?v={MEDIA_VERSION}"

_DAY = "public, max-age=86400"
_MONTH = "public, max-age=2592000"
_JS = "application/javascript; charset=utf-8"

_YEAR = "public, max-age=31536000, immutable"
_GLB = "model/gltf-binary"

# Fixed allowlist: only these names are served, so no path reaches the
# filesystem. The videos and posters are rendered from the page itself by
# `scripts/atlas_video/render.py`. The three.js r149 modules (incl. the
# RoomEnvironment for image-based lighting) are vendored and never change
# (`scripts/atlas_meshes/vendor_three.py`). The meshes (#841) are rebuilt by
# `scripts/atlas_meshes/build_meshes.py` under the same names, so they and the
# media get a month and revalidate by ETag.
ASSETS: dict[str, tuple[str, str]] = {
    "atlas.css": ("text/css; charset=utf-8", _DAY),
    "app.js": (_JS, _DAY),
    "three.module.js": (_JS, _YEAR),
    "GLTFLoader.js": (_JS, _YEAR),
    "BufferGeometryUtils.js": (_JS, _YEAR),
    "RoomEnvironment.js": (_JS, _YEAR),
    "mesh-figure.glb": (_GLB, _MONTH),
    "mesh-spine.glb": (_GLB, _MONTH),
    "mesh-knee.glb": (_GLB, _MONTH),
    "mesh-shoulder.glb": (_GLB, _MONTH),
    "ATTRIBUTION.md": ("text/markdown; charset=utf-8", _DAY),
    "poster-sk.jpg": ("image/jpeg", _MONTH),
    "poster-en.jpg": ("image/jpeg", _MONTH),
    "poster-sk-start.jpg": ("image/jpeg", _MONTH),
    "poster-en-start.jpg": ("image/jpeg", _MONTH),
    "og-sk.jpg": ("image/jpeg", _MONTH),
    "og-en.jpg": ("image/jpeg", _MONTH),
    "video-sk.mp4": ("video/mp4", _MONTH),
    "video-en.mp4": ("video/mp4", _MONTH),
}

# The atlas page gets its own CSP (per-route, #534): scripts and styles only
# from this origin, no inline script and no inline handler. three.js and its
# GLTFLoader are same-origin ES modules (no import map, which would be an
# inline script) and the meshes are plain GLB fetched from this origin
# (`connect-src 'self'`), uncompressed, so no WASM decoder and no
# 'wasm-unsafe-eval' is needed (#841). `style-src-attr`
# stays open because app.js writes legend swatches as `style="background:…"`
# and the labels are positioned through the CSSOM.
ATLAS_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "script-src-attr 'none'; "
    "style-src 'self'; "
    "style-src-attr 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'none'; "
    "upgrade-insecure-requests"
)

_ATLAS_HTML: str | None = None


def atlas_page_html() -> str:
    global _ATLAS_HTML  # noqa: PLW0603
    if _ATLAS_HTML is None:
        _ATLAS_HTML = (ATLAS_DIR / "index.html").read_text(encoding="utf-8")
    return _ATLAS_HTML


def asset_response(name: str) -> Response:
    """One allowlisted file. FileResponse answers ``Range`` with 206 (Safari
    needs that to play a <video>) and adds ETag / Last-Modified."""
    spec = ASSETS.get(name)
    if spec is None:
        return Response("not found", status_code=404)
    media_type, cache_control = spec
    return FileResponse(
        ATLAS_DIR / name,
        media_type=media_type,
        headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
    )


# ── Use-case page ─────────────────────────────────────────────────────────

_COPY: dict[str, dict] = {
    "sk": {
        "alt": "en",
        "crumb": "Pohybový atlas",
        "title": "Pohybový atlas z lekárskych správ | Zdravomat",
        "description": (
            "Skutočný prípad autora: štyri ortopedické dokumenty a jeden popis MR, z ktorých "
            "Claude postavil 3D atlas chrbta, kolena a ramena."
        ),
        "video_name": "Od lekárskych správ k interaktívnemu 3D vysvetleniu",
        "video_label": "Video: ukážka pohybového atlasu",
        "h1": "Od lekárskych správ k interaktívnemu 3D vysvetleniu",
        "lede": (
            "Zdravomat nie je len pre onkologických pacientov. Tu si človek s ťažkosťami s "
            "chrbtom, kolenom a ramenom nechal v Claude zo svojich ortopedických správ postaviť "
            "3D model nálezu a cviky, ktoré si vezme k fyzioterapeutovi."
        ),
        "real": (
            "<p>Skutočný prípad autora: jeho vlastné ortopedické správy, zverejnené z jeho "
            "rozhodnutia. Claude z nich vytvoril 3D pohybový atlas. Je schematický a nie je to "
            "lekárska rada.</p>"
            "<p>Autorom Zdravomatu je Peter Fusek. Vymyslená pacientka z "
            '<a href="/demo">ukážky</a> s týmto prípadom nemá nič spoločné.</p>'
        ),
        "video_alt": (
            "Video (82 sekúnd, bez zvuku) prejde tri oblasti: driekovú chrbticu, pravé koleno a "
            "ľavé rameno. Pri každej strieda Petrov nález so zdravým stavom, najprv na úrovni "
            "kĺbu a kostí, potom svalov a šliach, a ukáže dva animované cviky."
        ),
        "sections": [
            (
                "Problém",
                "<p>Tri bežné ťažkosti: spodná časť chrbta (prechod L5/S1), preskakovanie v pravom "
                "kolene a bolesť ľavého ramena pri zdvihnutí ruky. K nim štyri ortopedické "
                "dokumenty a jeden popis MR, písané lekárskym jazykom. Z textu si človek ťažko "
                "predstaví, čo "
                "nález znamená pri pohybe a na čo sa opýtať fyzioterapeuta.</p>",
            ),
            (
                "Čo dodal Zdravomat",
                "<p>Profil v Zdravomate je typu „všeobecný“ (nie onkologický) a obsahuje 232 "
                "dokumentov. Claude si cez pripojenie k Zdravomatu (MCP) prečítal štyri "
                "ortopedické dokumenty a jeden popis MR a vybral z nich fakty: diagnózy, nálezy "
                "a odporúčania, "
                "každý s odkazom na dokument, "
                "z ktorého pochádza.</p>"
                '<ul class="docs">'
                "<li>Ortopedická správa <span>8. 10. 2026</span></li>"
                "<li>Popis MR pravého kolena <span>8. 10. 2026</span></li>"
                "<li>Ortopedická správa <span>11. 11. 2026</span></li>"
                "<li>Ortopedický záznam, ľavé rameno <span>19. 2. 2025</span></li>"
                "<li>Ortopedický záznam, ľavé rameno <span>22. 4. 2025</span></li>"
                "</ul>"
                "<p>Dokumenty uvádzame len typom a dátumom. Odkazy na ne vidí iba ich majiteľ "
                "vo vlastnom rozhovore.</p>"
                "<p><b>Čo si Claude všimol:</b> správa z 11. 11. 2026 cituje MR kolena inak, než "
                "znie samotný popis rádiológa. Keďže každý fakt viedol k svojmu dokumentu, rozdiel "
                "bol viditeľný. Atlas vychádza z popisu rádiológa, upozorňuje na to a otázku "
                "necháva ortopédovi.</p>",
            ),
            (
                "Čo postavil Claude",
                "<p>Claude artefakt: interaktívny 3D atlas troch oblastí.</p>"
                "<ul>"
                "<li><b>Tri úrovne priblíženia:</b> postava, kĺb a kosti, svaly a šľachy.</li>"
                "<li><b>Nález oproti zdravému stavu:</b> prepínač „Petrov nález“ a „Zdravý "
                "stav“ a režim Porovnať, ktorý ich strieda.</li>"
                "<li><b>Ovládanie:</b> prehrať a pozastaviť, posúvať pohyb, otáčať a "
                "približovať.</li>"
                "<li><b>12 animovaných cvikov</b> s postupom krok za krokom v bežnej reči.</li>"
                "</ul>"
                "<p>Vzniklo to v jednom rozhovore, bez ručného písania kódu.</p>",
            ),
        ],
        "try": "Vyskúšať interaktívny atlas",
        "try_note": "",
        "limits_h": "Hranice",
        "limits": (
            "<p>Model je schematický a zostavený z textu lekárskych správ. Nezobrazuje skutočné "
            "snímky.</p>"
            "<p>Kosti, svaly a postava v atlase sú ilustračná všeobecná anatómia z modelu "
            "BodyParts3D (© The Database Center for Life Science, licencia CC BY 4.0, upravené), "
            "nie snímky autora. Nález je do nej zakreslený podľa textu správ. "
            '<a href="/movement-atlas/ATTRIBUTION.md">Zdroj a licencia</a>.</p>'
            "<p>Cviky sú bežné príklady na posúdenie fyzioterapeutom. Nie sú predpisom ani "
            "lekárskou radou. Ortopéd predpísal rehabilitáciu všeobecne, nie tieto konkrétne "
            "cviky.</p>"
            "<p>Atlas nenahrádza lekára ani fyzioterapeuta.</p>"
        ),
        "how_h": "Ako si spraviť to isté",
        "how": (
            "<ol>"
            "<li><b>Dajte správy do Zdravomatu.</b> Pošlite ich e-mailom, alebo sa prihláste "
            "cez Google a nechajte si vytvoriť nový priečinok na Google Drive "
            '(<a href="@start">ako začať</a>).</li>'
            '<li><b>Pripojte Zdravomat ku Claude</b> ako konektor (<a href="@ask#connect">'
            "postup</a>).</li>"
            "<li><b>Požiadajte vlastnými slovami:</b> „Prečítaj si moje ortopedické správy a "
            "postav z nich interaktívne vysvetlenie nálezu. Pri každom fakte uveď dokument a "
            "upozorni ma, ak si správy protirečia.“</li>"
            "<li><b>Výsledok vezmite k lekárovi alebo fyzioterapeutovi.</b> Rozhodujú oni.</li>"
            "</ol>"
            "<p>Zdravomat beží v EÚ (Slovensko) na našom vlastnom serveri. AI asistent je "
            "samostatná služba, ktorú si pripájate vy: to, na čo sa v nej pýtate, ide tomuto "
            "asistentovi.</p>"
        ),
    },
    "en": {
        "alt": "sk",
        "crumb": "Movement atlas",
        "title": "Movement atlas from medical reports | Oncofiles",
        "description": (
            "A real case of the author: from four orthopaedic documents and one MRI description "
            "Claude built a 3D atlas of the back, knee and shoulder."
        ),
        "video_name": "Movement atlas: from medical reports to an interactive 3D explanation",
        "video_label": "Video: the movement atlas in use",
        "h1": "From medical reports to an interactive 3D explanation",
        "lede": (
            "Oncofiles is not only for oncology patients. Here a person with back, knee and "
            "shoulder trouble had Claude turn their orthopaedic reports into a 3D model of the "
            "findings and exercises to take to a physiotherapist."
        ),
        "real": (
            "<p>A real case of the author: his own orthopaedic reports, published by his choice. "
            "Claude built a 3D movement atlas from them. It is schematic and not medical "
            "advice.</p>"
            "<p>The author of Oncofiles is Peter Fusek. The invented patient in the "
            '<a href="/demo">demo</a> has nothing to do with this case.</p>'
        ),
        "video_alt": (
            "The video (82 seconds, no sound) goes through three areas: the lower back, the right "
            "knee and the left shoulder. For each one it alternates Peter's finding with the "
            "healthy state, first at the level of the joint and bones, then muscles and tendons, "
            "and shows two animated exercises."
        ),
        "sections": [
            (
                "The problem",
                "<p>Three everyday complaints: the lower back (the L5/S1 segment), a clicking "
                "right knee and a left shoulder that hurts when the arm is raised. With them, "
                "four orthopaedic documents and one MRI description, written in medical "
                "language. From the text alone "
                "it is hard to picture what a finding means in motion, or what to ask a "
                "physiotherapist.</p>",
            ),
            (
                "What Oncofiles supplied",
                "<p>The Oncofiles profile is of the “general” type (not oncology) and holds 232 "
                "documents. Through the Oncofiles connector (MCP) Claude read four orthopaedic "
                "documents and one MRI description and took the facts from them: "
                "diagnoses, findings and recommendations, each linked to the "
                "document it comes from.</p>"
                '<ul class="docs">'
                "<li>Orthopaedic report <span>8 Oct 2026</span></li>"
                "<li>MRI description, right knee <span>8 Oct 2026</span></li>"
                "<li>Orthopaedic report <span>11 Nov 2026</span></li>"
                "<li>Orthopaedic record, left shoulder <span>19 Feb 2025</span></li>"
                "<li>Orthopaedic record, left shoulder <span>22 Apr 2025</span></li>"
                "</ul>"
                "<p>The documents are listed by type and date only. Links to them are visible "
                "only to their owner, in his own conversation.</p>"
                "<p><b>What Claude noticed:</b> the report of 11 Nov 2026 quotes the knee MRI "
                "differently from the radiologist's own description. Because every fact led back "
                "to its document, the mismatch was visible. The atlas follows the radiologist's "
                "description, says so, and leaves the question to the orthopaedist.</p>",
            ),
            (
                "What Claude built",
                "<p>A Claude artifact: an interactive 3D atlas of the three areas.</p>"
                "<ul>"
                "<li><b>Three zoom levels:</b> the figure, the joint and bones, muscles and "
                "tendons.</li>"
                "<li><b>The finding next to the healthy state:</b> a switch between “Peter's "
                "finding” and “Healthy state”, and a Compare mode that alternates them.</li>"
                "<li><b>Controls:</b> play and pause, scrub through the movement, rotate and "
                "zoom.</li>"
                "<li><b>12 animated exercises</b> with step-by-step text in plain language.</li>"
                "</ul>"
                "<p>It was made in one conversation, without writing code by hand.</p>",
            ),
        ],
        "try": "Try the interactive atlas",
        "try_note": "The atlas interface is in Slovak only.",
        "limits_h": "Limits",
        "limits": (
            "<p>The model is schematic and built from the text of the medical reports. It does "
            "not show real scans.</p>"
            "<p>The bones, muscles and figure in the atlas are general, illustrative anatomy "
            "from the BodyParts3D model (© The Database Center for Life Science, CC BY 4.0 "
            "licence, modified), not the author's own images. The findings are drawn onto it "
            "from the text of the reports. "
            '<a href="/movement-atlas/ATTRIBUTION.md">Source and licence</a>.</p>'
            "<p>The exercises are common examples for a physiotherapist to review. They are not a "
            "prescription and not medical advice. The orthopaedist prescribed rehabilitation in "
            "general, not these specific exercises.</p>"
            "<p>The atlas does not replace a doctor or a physiotherapist.</p>"
        ),
        "how_h": "How to do the same",
        "how": (
            "<ol>"
            "<li><b>Put your reports into Oncofiles.</b> Send them by e-mail, or sign in with "
            "Google and let Oncofiles create a new Google Drive folder "
            '(<a href="@start">how to start</a>).</li>'
            '<li><b>Connect Oncofiles to Claude</b> as a connector (<a href="@ask#connect">'
            "steps</a>).</li>"
            "<li><b>Ask in your own words:</b> “Read my orthopaedic reports and build an "
            "interactive explanation of the findings. Name the document behind every fact and "
            "tell me where the reports contradict each other.”</li>"
            "<li><b>Take the result to your doctor or physiotherapist.</b> They decide.</li>"
            "</ol>"
            "<p>The Oncofiles server runs in the EU (Slovakia) on our own hardware. The AI "
            "assistant is a separate service that you connect: what you ask about in it goes to "
            "that assistant.</p>"
        ),
    },
}


def _video_json_ld(lang: str) -> str:
    c = _COPY[lang]
    data = {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": c["video_name"],
        "description": c["video_alt"],
        "thumbnailUrl": f"{SITE}{ATLAS_PATH}/poster-{lang}.jpg{MEDIA_QUERY}",
        "contentUrl": f"{SITE}{ATLAS_PATH}/video-{lang}.mp4{MEDIA_QUERY}",
        "uploadDate": UPLOAD_DATETIME,
        "duration": f"PT{VIDEO_SECONDS}S",
        "inLanguage": lang,
        "width": VIDEO_SIDE_PX,
        "height": VIDEO_SIDE_PX,
        "isFamilyFriendly": True,
        "publisher": {"@type": "Organization", "name": "Oncofiles", "url": f"{SITE}/"},
    }
    # "</" cannot end the script element early
    return json.dumps(data, ensure_ascii=False, indent=2).replace("</", "<\\/")


# The first play starts at data-start (the landing does the same, plus
# visibility-driven playback, in its own script). Nothing starts by itself
# here: people come to this page to read. Inline like the landing's script;
# the public-page CSP allows it (#534).
_START_SCRIPT = """<script>
(function () {
  var v = document.querySelector('video[data-start]');
  if (!v) return;
  var start = parseFloat(v.getAttribute('data-start')) || 0;
  var pending = true;
  function applyStart() {
    if (!pending || v.readyState < 1) return;
    pending = false;
    if (v.currentTime < start && start < v.duration) v.currentTime = start;
  }
  v.addEventListener('play', applyStart);
  v.addEventListener('loadedmetadata', function () { if (!v.paused) applyStart(); });
  // Scrubbing before the first play: the person chose the position.
  v.addEventListener('seeking', function () { if (v.paused) pending = false; });
})();
</script>"""


def use_case_page_html(lang: str) -> str:
    """The use-case page in the shared shell (#1645). Its one executable inline
    script is hashed by the route (``csp_hashes``)."""
    from oncofiles import site_pages

    c = _COPY[lang]
    video = f"{ATLAS_PATH}/video-{lang}.mp4{MEDIA_QUERY}"
    # the frame the video starts at
    start_poster = f"{ATLAS_PATH}/poster-{lang}-start.jpg{MEDIA_QUERY}"
    sections = "\n".join(f"<h2>{h}</h2>\n{body}" for h, body in c["sections"])
    try_note = f' <span class="fine">{c["try_note"]}</span>' if c["try_note"] else ""
    head = f"""  <meta property="og:video" content="{SITE}{video}">
  <meta property="og:video:type" content="video/mp4">
  <meta property="og:video:width" content="{VIDEO_SIDE_PX}">
  <meta property="og:video:height" content="{VIDEO_SIDE_PX}">
  <script type="application/ld+json">
{_video_json_ld(lang)}
</script>"""
    body = f"""<h1>{c["h1"]}</h1>
<p class="intro">{c["lede"]}</p>
{c["real"]}
<figure>
  <video controls muted playsinline preload="metadata" data-start="{VIDEO_START_SECONDS}"
    width="{VIDEO_SIDE_PX}" height="{VIDEO_SIDE_PX}" poster="{start_poster}" src="{video}"
    aria-label="{c["video_label"]}" aria-describedby="video-alt"></video>
  <figcaption id="video-alt">{c["video_alt"]}</figcaption>
</figure>
<p class="try-actions"><a class="btn" href="{ATLAS_PATH}">{c["try"]}</a>{try_note}</p>
{sections}
<h2>{c["limits_h"]}</h2>
{c["limits"]}
<h2>{c["how_h"]}</h2>
{c["how"]}"""
    return site_pages.render_article(
        site_pages.Article(
            lang=lang,
            path=USE_CASE_PATHS[lang],
            title=c["title"],
            description=c["description"],
            crumb=c["crumb"],
            body=body,
            alt_path=USE_CASE_PATHS[c["alt"]],
            closing=True,
            image=(
                f"{ATLAS_PATH}/og-{lang}.jpg{MEDIA_QUERY}",
                "image/jpeg",
                1200,
                630,
            ),
            head=head,
            scripts=_START_SCRIPT + "\n",
        )
    )
