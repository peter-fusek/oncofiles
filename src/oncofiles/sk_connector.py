"""The Zdravomat MCP connector on the Slovak host (#1310, maintainer decision
2026-12-11, option a).

``https://zdravomat.sk/mcp`` is the SAME server as ``https://oncofiles.com/mcp``
(one process, one token store, one tool surface). On a request whose ``Host``
is the Slovak site (``site_lang.sk_hostnames()``, only while ``SK_SITE_URL``
is set) the connector speaks Slovak under the Zdravomat brand:

* **OAuth discovery per host.** ``/.well-known/oauth-authorization-server``,
  ``/.well-known/openid-configuration`` and the protected-resource metadata
  answer with the Slovak origin (issuer, endpoints, resource,
  ``authorization_servers``), and a 401 from ``/mcp`` points its
  ``WWW-Authenticate`` ``resource_metadata`` at the Slovak host
  (:class:`SkConnectorMiddleware`). RFC 8414 wants the issuer to be the URL
  the metadata was fetched from, so each host is its own issuer.
* **One token store.** Tokens are opaque and the bearer check carries no
  audience (FastMCP's ``BearerAuthBackend`` is built without a
  ``resource_server_url``, and no ``iss`` goes into the authorization
  response), so a token issued on either host works on both. A connector
  only ever uses the host it was added with.
* **Brand.** ``initialize`` answers ``serverInfo.name`` ``Zdravomat``; the
  server instructions stay English (the model reads them, the user never
  does) with the product named Zdravomat and a rule to answer in the user's
  language (:func:`install_init_brand`). Clients on protocol 2026-07-28
  skip ``initialize``: ``server/discover`` gets the same instructions
  (:func:`discover_middleware`) and the ``serverInfo`` ``_meta`` stamp of
  every result names Zdravomat (:func:`localize_server_info_stamp`). The
  only Slovak in the MCP surface is the display ``title`` of each user
  tool (:data:`USER_TOOL_TITLES_SK`, a user-facing content table keyed by
  the English tool names, read by ``tool_surface.with_meta``); tool names,
  descriptions and parameters stay English on both hosts. The consent page
  and its refusals are Slovak (``server._consent_page`` /
  ``_send_authorize_refusal``), and the sign-in step of the flow
  (``/dashboard?next=/authorize…``) is served on the Slovak host
  (``site_lang.resolve``), so the session cookie is set there.

With ``SK_SITE_URL`` unset, and on any other host, nothing here changes a
byte: the middleware hands the very same scope / receive / send on, and the
initialization options are returned as they are (lock tests:
``tests/test_1310_zdravomat_connector.py``). Logs carry codes only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from oncofiles import site_lang

logger = logging.getLogger(__name__)

SERVER_NAME_SK = "Zdravomat"

# The well-known paths whose JSON names our own origin.
METADATA_PREFIXES = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
    "/.well-known/oauth-protected-resource",
)
METADATA_MAX_BYTES = 64 * 1024


# ── which site is asking ─────────────────────────────────────────────────────


def host_is_sk(host: str) -> bool:
    return site_lang.enabled() and site_lang.site_for_host(host) == site_lang.SK


def scope_is_sk(scope) -> bool:
    """The ASGI request's ``Host`` is the Slovak site (feature on only)."""
    if not site_lang.enabled():
        return False
    for key, value in scope.get("headers") or []:
        if key.lower() == b"host":
            return host_is_sk(value.decode("latin-1"))
    return False


def request_is_sk() -> bool:
    """The current HTTP request (FastMCP's request context) came to the
    Slovak host. False outside a request (stdio, in-process) and while off."""
    if not site_lang.enabled():
        return False
    from fastmcp.server.dependencies import get_http_request

    try:
        request = get_http_request()
    except RuntimeError:
        return False
    return host_is_sk(request.headers.get("host", ""))


# ── initialize: serverInfo + instructions ────────────────────────────────────

# Server instructions are read by the model, never shown to the user, so they
# stay English on both hosts (technical text is English only). On the Slovak
# host they name the product Zdravomat and ask for answers in the user's
# language.
LANGUAGE_NOTE = (
    "LANGUAGE: Zdravomat is the Slovak edition of this service. Always answer in the "
    "language the user writes in."
)


def instructions_for_sk(english: str | None) -> str | None:
    """The English instructions with the product named Zdravomat, after
    :data:`LANGUAGE_NOTE`."""
    if not english:
        return english
    return LANGUAGE_NOTE + "\n\n" + english.replace("Oncofiles", SERVER_NAME_SK)


def localize_init_options(options):
    """The initialization options of THIS request: on the Slovak host a copy
    with the Zdravomat name and :func:`instructions_for_sk`, else ``options``
    itself (the very same object)."""
    if not request_is_sk():
        return options
    from oncofiles import server_info

    base = site_lang.sk_base()
    return options.model_copy(
        update={
            "server_name": SERVER_NAME_SK,
            "instructions": instructions_for_sk(options.instructions),
            # #1256: the Slovak site's own website and icon URLs
            "website_url": base,
            "icons": server_info.icons(base, sk=True),
        }
    )


def localize_server_info_stamp(stamp):
    """The ``serverInfo`` ``_meta`` stamp of THIS request (protocol 2026-07-28
    and later, where every result carries it): on the Slovak host the same
    stamp named Zdravomat, else ``stamp`` itself. The SDK hands out a fresh
    copy per access, so renaming it never touches server state."""
    if not request_is_sk() or not isinstance(stamp, dict):
        return stamp
    from oncofiles import server_info

    base = site_lang.sk_base()
    out = {**stamp, "name": SERVER_NAME_SK}
    if "websiteUrl" in stamp:
        out["websiteUrl"] = base
    if "icons" in stamp:
        out["icons"] = server_info.icon_dicts(base, sk=True)
    return out


def install_init_brand(low_level_server) -> None:
    """Brand the low-level server for the Slovak host, in both protocol eras.
    Idempotent.

    * **Handshake era** (``initialize``): wrap ``create_initialization_options``
      (called once per stateless request, inside the request's context) so
      ``initialize`` names Zdravomat with :func:`instructions_for_sk`.
    * **2026-07-28 era** (``server/discover`` and the ``serverInfo`` ``_meta``
      stamp the SDK adds to every result): ``server/discover`` never calls
      ``create_initialization_options``, and the stamp is read from the
      ``server_info_stamp`` property, so the server's class is swapped for a
      subclass whose property goes through :func:`localize_server_info_stamp`.
      The discover instructions are rewritten by :class:`SkDiscoverMiddleware`.
    """
    current = low_level_server.create_initialization_options
    if not getattr(current, "_sk_brand", False):

        def create_initialization_options(*args, **kwargs):
            return localize_init_options(current(*args, **kwargs))

        create_initialization_options._sk_brand = True  # type: ignore[attr-defined]
        low_level_server.create_initialization_options = create_initialization_options

    base = type(low_level_server)
    if getattr(base, "_sk_brand", False):
        return

    class _SkBrandedServer(base):  # type: ignore[misc, valid-type]
        _sk_brand = True

        @property
        def server_info_stamp(self):
            return localize_server_info_stamp(super().server_info_stamp)

    _SkBrandedServer.__name__ = _SkBrandedServer.__qualname__ = f"SkBranded{base.__name__}"
    low_level_server.__class__ = _SkBrandedServer


def localize_discover_result(result):
    """A ``server/discover`` result of THIS request: on the Slovak host a copy
    with :func:`instructions_for_sk`, else ``result`` itself (the very same
    object, so the English host is byte for byte unchanged)."""
    if not request_is_sk():
        return result
    if isinstance(result, dict):
        if "instructions" not in result:
            return result
        return {**result, "instructions": instructions_for_sk(result["instructions"])}
    instructions = getattr(result, "instructions", None)
    if instructions is None:
        return result
    return result.model_copy(update={"instructions": instructions_for_sk(instructions)})


def discover_middleware():
    """The FastMCP middleware that brands ``server/discover`` on the Slovak
    host (built lazily: this module imports no FastMCP at import time)."""
    from fastmcp.server.middleware.middleware import Middleware

    class SkDiscoverMiddleware(Middleware):
        """``server/discover`` (protocol 2026-07-28) answers the Slovak host
        with :func:`instructions_for_sk`; its ``serverInfo`` stamp is branded
        by :func:`install_init_brand`."""

        async def on_discover(self, context, call_next):
            return localize_discover_result(await call_next(context))

    return SkDiscoverMiddleware()


# ── user-facing content: Slovak display titles keyed by English tool names ──
# Twins of tool_surface.USER_TOOL_TITLES, shown only on the Zdravomat host.

USER_TOOL_TITLES_SK: dict[str, str] = {
    "artifact_add_version": "Zaznamenať novú verziu aplikácie",
    "artifact_archive": "Archivovať aplikáciu",
    "artifact_get": "Zaregistrovaná aplikácia",
    "artifact_list": "Moje aplikácie a artefakty",
    "artifact_register": "Zaregistrovať aplikáciu",
    "add_clinical_record": "Pridať klinický záznam",
    "add_clinical_record_note": "Pridať poznámku ku klinickému záznamu",
    "add_treatment_event": "Pridať udalosť liečby",
    "calendar_auth_enable": "Pripojiť Google Kalendár",
    "confirm_lesion_link": "Potvrdiť alebo zamietnuť prepojenie lézie",
    "correct_fact": "Opraviť hodnotu",
    "curated_folder_status": "Stav spracovania priečinka",
    "dashboard_feed": "Prehľad hodnôt pre nástenku",
    "delete_clinical_record": "Vymazať klinický záznam",
    "delete_conversation": "Vymazať záznam v denníku",
    "delete_document": "Presunúť dokument do koša",
    "delete_treatment_event": "Vymazať udalosť liečby",
    "diary_add": "Pridať záznam do denníka",
    "document_detail": "Detail dokumentu s hodnotami",
    "document_text": "Prečítať text dokumentu",
    "encounter_detail": "Detail návštevy",
    "exercise_program": "Cvičebný program od terapeuta",
    "visit_brief": "Čo je nové od poslednej návštevy",
    "genetic_predispositions": "Výsledky spotrebiteľského DNA testu",
    "export_document_package": "Exportovať balík dokumentov",
    "export_manifest": "Exportovať zoznam dokumentov",
    "export_patient_summary": "Exportovať súhrn pacienta",
    "fact_catalog": "Ktoré laboratórne hodnoty a markery sú v záznamoch",
    "fact_series": "Laboratórne hodnoty v čase (krvné testy, markery)",
    "fhir_capabilities": "Možnosti FHIR",
    "fhir_read": "Prečítať zdroj FHIR",
    "fhir_search": "Vyhľadať zdroje FHIR",
    "gdrive_auth_callback": "Dokončiť pripojenie Google Drive",
    "gdrive_auth_status": "Stav pripojenia Google Drive",
    "gdrive_auth_url": "Pripojiť Google Drive",
    "get_calendar_event": "Udalosť z kalendára",
    "get_clinical_record": "Klinický záznam",
    "get_conversation": "Záznam z denníka",
    "get_conversation_stats": "Štatistika denníka",
    "get_document": "Dokument podľa názvu",
    "get_document_by_id": "Dokument",
    "get_document_group": "Časti dokumentu",
    "get_document_versions": "Verzie dokumentu",
    "get_email": "E-mail",
    "get_journey_timeline": "Časová os starostlivosti",
    "get_patient_context": "Profil pacienta",
    "get_preventive_care_status": "Preventívne prehliadky v záznamoch",
    "get_record_audit": "História zmien záznamu",
    "get_related_documents": "Súvisiace dokumenty",
    "get_treatment_event": "Udalosť liečby",
    "gmail_auth_enable": "Pripojiť Gmail",
    "health_facts_preview": "Náhľad zdravotných údajov pred uložením",
    "health_facts_retract": "Odvolať uložené zdravotné údaje",
    "health_facts_save": "Uložiť zdravotné údaje z rozhovoru",
    "health_record_summary": "Súhrn môjho zdravotného záznamu",
    "imaging_overview": "Prehľad zobrazovacích vyšetrení",
    "integration_status": "Pripojené služby",
    "list_clinical_record_notes": "Poznámky ku klinickému záznamu",
    "list_clinical_records": "Zoznam klinických záznamov",
    "list_documents": "Zoznam dokumentov",
    "list_patients": "Moji pacienti",
    "list_trash": "Obsah koša",
    "log_conversation": "Uložiť reláciu do denníka",
    "agent_rules": "Pravidlá pre asistenta",
    "agent_rules_import": "Importovať pravidlá pre asistenta",
    "agent_rules_upsert": "Pridať alebo upraviť pravidlo pre asistenta",
    "care_options_import": "Importovať možnosti liečby",
    "care_options_summary": "Zvažované možnosti liečby",
    "care_options_upsert": "Pridať alebo upraviť možnosť liečby",
    "care_runs_import": "Importovať vyhľadávania možností liečby",
    "care_runs_upsert": "Pridať alebo upraviť vyhľadávanie možností liečby",
    "care_signals_import": "Importovať signály",
    "care_signals_summary": "Signály pre pacienta",
    "care_signals_upsert": "Pridať alebo upraviť signál",
    "care_sources_import": "Importovať sledované zdroje",
    "care_sources_upsert": "Pridať alebo upraviť sledovaný zdroj",
    "doctor_questions_import": "Importovať otázky pre lekára",
    "doctor_questions_summary": "Otázky pre lekára",
    "doctor_questions_upsert": "Pridať alebo upraviť otázku pre lekára",
    "outreach_add_message": "Zaznamenať oslovenie",
    "outreach_due": "Kontakty na oslovenie",
    "outreach_get": "Kontakt na oslovenie",
    "outreach_import": "Importovať kontakty na oslovenie",
    "outreach_list": "Zoznam kontaktov na oslovenie",
    "outreach_set_stage": "Zmeniť fázu kontaktu",
    "outreach_summary": "Súhrn oslovení",
    "outreach_upsert_lead": "Pridať alebo upraviť kontakt",
    "patient_everything": "Všetky záznamy pacienta (FHIR)",
    "patient_overview": "Prehľad pacienta",
    "people_and_places": "Lekári a inštitúcie",
    "restore_clinical_record": "Obnoviť klinický záznam",
    "restore_conversation": "Obnoviť záznam v denníku",
    "restore_document": "Obnoviť dokument z koša",
    "restore_treatment_event": "Obnoviť udalosť liečby",
    "search_calendar_events": "Vyhľadať udalosti v kalendári",
    "search_conversations": "Vyhľadať v denníku",
    "search_documents": "Vyhľadať dokumenty",
    "search_emails": "Vyhľadať e-maily",
    "search_notes": "Vyhľadať poznámky",
    "select_patient": "Vybrať pacienta",
    "timeline": "Časová os udalostí",
    "unverify_fact": "Označiť hodnotu ako neoverenú",
    "update_clinical_record": "Upraviť klinický záznam",
    "update_document_category": "Zmeniť kategóriu dokumentu",
    "update_patient_context": "Upraviť profil pacienta",
    "update_treatment_event": "Upraviť udalosť liečby",
    "upload_document": "Nahrať dokument",
    "verify_fact": "Označiť hodnotu ako overenú",
    "view_document": "Zobraziť dokument",
    "whoami": "Kto som",
}  # fmt: skip


def tool_title(name: str, english: str | None) -> str | None:
    """The title a client sees: the Slovak twin on the Slovak host."""
    if english is not None and request_is_sk():
        return USER_TOOL_TITLES_SK.get(name, english)
    return english


# ── OAuth discovery per host ─────────────────────────────────────────────────


def _rebase(value: str, origin: str, sk: str) -> str:
    if value == origin or value == origin + "/":
        return sk + value[len(origin) :]
    if value.startswith(origin + "/"):
        return sk + value[len(origin) :]
    return value


def rebase_json(data: Any, origin: str, sk: str) -> Any:
    """Every string value that is ``origin`` or a URL under it, moved to ``sk``."""
    if isinstance(data, str):
        return _rebase(data, origin, sk)
    if isinstance(data, list):
        return [rebase_json(v, origin, sk) for v in data]
    if isinstance(data, dict):
        return {k: rebase_json(v, origin, sk) for k, v in data.items()}
    return data


def rebase_www_authenticate(value: str, origin: str, sk: str) -> str:
    """The ``resource_metadata="…"`` URL of a ``WWW-Authenticate`` value."""
    return value.replace(f'"{origin}/', f'"{sk}/')


def _origin_of(url: str) -> str:
    return site_lang._origin(str(url or "")) or ""


class SkConnectorMiddleware:
    """Pure ASGI. Off, or a request to any host but the Slovak one: the app is
    called with the very same scope, receive and send.

    On the Slovak host: a GET of a discovery document (``METADATA_PREFIXES``)
    answered 200 with JSON gets every URL under the OAuth provider's origin
    moved to the Slovak origin; any 401 gets the same done to its
    ``WWW-Authenticate`` header. ``origin_getter`` returns the provider's
    ``base_url`` (read per request, so a replaced provider is honoured).
    """

    def __init__(self, app, origin_getter: Callable[[], str | None] | None = None) -> None:
        self.app = app
        self._origin_getter = origin_getter or (lambda: site_lang.LEGACY_ORIGIN)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope_is_sk(scope):
            await self.app(scope, receive, send)
            return
        origin = _origin_of(self._origin_getter() or "")
        sk = site_lang.sk_base()
        if not origin or not sk or origin == sk:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""
        if scope.get("method") == "GET" and path.startswith(METADATA_PREFIXES):
            await self._metadata(scope, receive, send, origin, sk)
            return

        async def send_401(message) -> None:
            if message["type"] == "http.response.start" and message.get("status") == 401:
                headers = []
                for k, v in message.get("headers") or []:
                    if k.lower() == b"www-authenticate":
                        v = rebase_www_authenticate(v.decode("latin-1"), origin, sk).encode(
                            "latin-1"
                        )
                    headers.append((k, v))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_401)

    async def _metadata(self, scope, receive, send, origin: str, sk: str) -> None:
        start: dict | None = None
        chunks: list[bytes] = []
        size = 0

        async def capture(message) -> None:
            nonlocal start, size
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            chunk = message.get("body", b"")
            chunks.append(chunk)
            size += len(chunk)
            if message.get("more_body"):
                return
            body = b"".join(chunks)
            headers = list(start.get("headers") or []) if start else []
            ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
            if (
                start is not None
                and start.get("status") == 200
                and ctype.startswith(b"application/json")
                and size <= METADATA_MAX_BYTES
            ):
                try:
                    data = json.loads(body)
                except ValueError:
                    logger.warning("sk_connector: metadata not rewritten (code=json_invalid)")
                else:
                    body = json.dumps(
                        rebase_json(data, origin, sk), ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    headers = [(k, v) for k, v in headers if k.lower() != b"content-length"]
                    headers.append((b"content-length", str(len(body)).encode("latin-1")))
                    start = dict(start, headers=headers)
            await send(start)
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, capture)
