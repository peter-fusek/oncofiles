"""Security switches in a weaker-than-default state (#1618).

One table of the runtime switches that loosen a protection. ``weaker()`` names
the ones that are loosened now: operator ``/readiness.security_switches`` shows
them and the startup log warns once per switch. Names only, never a value: an
allow-list entry or a host name can describe the deployment.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from oncofiles import config


@dataclass(frozen=True)
class Switch:
    env: str
    weaker: Callable[[], bool]
    effect: str  # what the loosened state gives up (startup log)


def _off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("false", "0", "no", "off")


def _trusts_everyone() -> bool:
    entries = {e.strip() for e in os.environ.get("TRUSTED_PROXIES", "").split(",")}
    return bool(entries & {"0.0.0.0/0", "::/0"})


SWITCHES: tuple[Switch, ...] = (
    Switch("RATE_LIMIT_ENABLED", lambda: _off("RATE_LIMIT_ENABLED"), "no request limits"),
    Switch("TRUSTED_PROXIES", _trusts_everyone, "any caller can set its own client address"),
    Switch(
        "MCP_OAUTH_ALLOW_UNBOUND",
        lambda: config.MCP_OAUTH_ALLOW_UNBOUND,
        "tokens without a signed-in account",
    ),
    Switch(
        "MCP_OAUTH_EXTRA_REDIRECT_URIS",
        lambda: bool(config.MCP_OAUTH_EXTRA_REDIRECT_URIS),
        "more OAuth return addresses than the built-in list",
    ),
    Switch(
        "PDF_RENDER_ISOLATION",
        lambda: os.environ.get("PDF_RENDER_ISOLATION", "") == "off",
        "user files are rendered in the server process",
    ),
    Switch(
        "CLOUD_AI_ENABLED",
        lambda: config.CLOUD_AI_ENABLED,
        "document text may go to a cloud model",
    ),
    Switch(
        "LOCAL_LLM_ALLOWED_HOSTS",
        lambda: bool(config.LOCAL_LLM_ALLOWED_HOSTS.strip()),
        "the model may run on a host outside the private network",
    ),
    Switch(
        "REOCR_SECOND_PASS_TILES",
        lambda: config.REOCR_SECOND_PASS_TILES == 1,
        "the second reading of a page repeats the first",
    ),
)


def weaker() -> list[Switch]:
    return [s for s in SWITCHES if s.weaker()]


def status() -> dict:
    """Operator readiness: how many switches are watched and which are loosened."""
    return {"watched": len(SWITCHES), "weaker_than_default": [s.env for s in weaker()]}
