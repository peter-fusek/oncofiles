"""Reject malformed DCR bodies on ``POST /register`` with 400, not 500 (#584).

The MCP SDK's ``RegistrationHandler`` calls ``await request.json()`` and only
catches pydantic ``ValidationError``. A body that is not valid JSON therefore
raises ``json.JSONDecodeError`` and surfaces as ``500 Internal Server Error``
with a full traceback in the logs — every internet probe of ``/register``
produced one (checked up to ``mcp`` 1.30.0). Since ``mcp`` 2 the handler
answers invalid JSON with ``400 invalid_client_metadata`` itself, but it still
reads a body of any size in full and echoes the JSON parser's message; the
guard stays for the body cap (413) and a fixed error description (canaries in
``tests/test_register_guard.py``).

RFC 7591 §3.2.2 says an invalid registration request gets ``400`` with
``error = invalid_client_metadata``. This raw-ASGI middleware buffers the
(small) request body for ``POST /register`` only, answers ``400`` when it is
not a JSON document, and otherwise replays the exact bytes to the SDK handler
unchanged. Every other path passes straight through.

#1555: the SDK answers every ``RegistrationError`` with 400 and an RFC 7591
code only, so the provider's capacity refusal
(``persistent_oauth.RegistrationCapacityError``) arrives as a 400 whose
``error_description`` starts with ``registration_capacity``. The guard answers
that one as ``429`` + ``Retry-After`` with ``error: registration_capacity``
(still the OAuth error body shape); every other answer is passed on byte for
byte.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

REGISTER_PATH = "/register"
# DCR metadata is a few hundred bytes; anything far larger is not a client.
MAX_REGISTER_BODY_BYTES = 64 * 1024
REGISTRATION_CAPACITY = "registration_capacity"
CAPACITY_RETRY_AFTER_S = 3600
# A 400 answer body larger than this is never a capacity refusal; passed on.
_MAX_INSPECT_BYTES = 4096


def _error_body(description: str) -> bytes:
    return json.dumps(
        {"error": "invalid_client_metadata", "error_description": description}
    ).encode("utf-8")


class RegisterJSONGuardMiddleware:
    """Map an invalid JSON body on ``POST /register`` to ``400``."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") != REGISTER_PATH
        ):
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        size = 0
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"") or b""
            size += len(chunk)
            if size > MAX_REGISTER_BODY_BYTES:
                await self._reject(send, "request body too large", status=413)
                return
            chunks.append(chunk)
            more_body = message.get("more_body", False)
        body = b"".join(chunks)

        try:
            json.loads(body)
        except (ValueError, UnicodeDecodeError):
            # Single-line log, no traceback: this is client noise (#415 lesson).
            logger.info("DCR /register: rejected non-JSON body (%d bytes)", len(body))
            await self._reject(send, "request body is not valid JSON")
            return

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, _CapacityRewriter(send))

    @staticmethod
    async def _reject(send, description: str, status: int = 400) -> None:
        payload = _error_body(description)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("latin-1")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


class _CapacityRewriter:
    """``send`` wrapper: a 400 whose description marks a capacity refusal
    becomes 429 ``registration_capacity`` (#1555); anything else unchanged."""

    def __init__(self, send):
        self._send = send
        self._held_start = None
        self._chunks: list[bytes] = []
        self._size = 0
        self._passing = True

    async def __call__(self, message):
        kind = message["type"]
        if kind == "http.response.start":
            if message.get("status") == 400:
                self._held_start = message
                self._passing = False
                return
            await self._send(message)
            return
        if kind != "http.response.body" or self._passing:
            await self._send(message)
            return
        chunk = message.get("body", b"") or b""
        self._chunks.append(chunk)
        self._size += len(chunk)
        if self._size > _MAX_INSPECT_BYTES:
            await self._flush(more_body=message.get("more_body", False))
            return
        if message.get("more_body", False):
            return
        body = b"".join(self._chunks)
        if _is_capacity_refusal(body):
            payload = json.dumps(
                {
                    "error": REGISTRATION_CAPACITY,
                    "error_description": "the daily client registration capacity is "
                    "reached; retry later",
                }
            ).encode("utf-8")
            await self._send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("latin-1")),
                        (b"cache-control", b"no-store"),
                        (b"retry-after", str(CAPACITY_RETRY_AFTER_S).encode("latin-1")),
                    ],
                }
            )
            await self._send({"type": "http.response.body", "body": payload})
            return
        await self._flush(more_body=False)

    async def _flush(self, *, more_body: bool) -> None:
        self._passing = True
        await self._send(self._held_start)
        await self._send(
            {"type": "http.response.body", "body": b"".join(self._chunks), "more_body": more_body}
        )


def _is_capacity_refusal(body: bytes) -> bool:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    desc = data.get("error_description")
    return isinstance(desc, str) and desc.startswith(REGISTRATION_CAPACITY + ":")
