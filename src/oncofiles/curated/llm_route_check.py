"""The lifespan's startup check of the per-task model routes (#1162).

A module of its own so ``server`` never imports the model client
(``curated.llm``) itself: it only asks whether a route is configured and
starts the background check, which reads the LiteLLM model list (a GET of
``/models``), never sends a completion and never touches document content.
"""

from __future__ import annotations


def configured() -> bool:
    """A ``LOCAL_LLM_MODEL_<TASK>`` env names a route (before any check)."""
    from oncofiles.curated import llm

    return bool(llm.configured_routes())


async def run() -> None:
    """``llm.validate_routes_at_startup``: one model-list check, retried
    while the list is unreadable; never blocks startup."""
    from oncofiles.curated import llm

    await llm.validate_routes_at_startup()
