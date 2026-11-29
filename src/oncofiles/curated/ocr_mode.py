"""Per-call request mode of the local-model OCR calls (#1044).

Production OCR (ingest transcription, the orientation question and its probe
readings, re-OCR / re-read passes and second-pass halves) runs with thinking
off through the #770 reasoning marker: ``llm.chat(thinking=False,
reasoning_marker=True)``, passed explicitly per call, never through the global
``LLM_REASONING_MARKER``. The near-empty retry (#806 / #931) already sent
exactly this mode before.

Rollback: runtime env ``LOCAL_LLM_OCR_REASONING_MARKER=false``
(``config.OCR_REASONING_MARKER``; the ``LOCAL_LLM_`` prefix lets the re-OCR
child inherit it) restores the pre-#1044 requests of every OCR caller: ingest
with the model's default thinking, the orientation question with
``thinking=False`` (``/no_think``, no marker), re-OCR passes per
``REOCR_THINKING``. ``REOCR_THINKING=on`` (explicit) is a rollback for the
re-OCR / re-read passes and halves only (model default thinking, no marker);
``off`` or unset follow this module.

``marker`` is the dry re-OCR compare's per-job override (#1047): ``True`` =
the marker mode, ``False`` = the pre-#1044 request (marker explicitly off),
``None`` = production (the env above). Classification, the LLM extractors and
the chat do not use this module.
"""

from __future__ import annotations

from oncofiles import config

# thinking off through the #770 marker: the production OCR request since #1044
MARKER_MODE: dict = {"thinking": False, "reasoning_marker": True}


def mode(legacy: dict, marker: bool | None = None) -> dict:
    """The keyword arguments of one OCR ``llm.chat`` call. ``legacy`` is the
    caller's pre-#1044 mode (sent unchanged under the rollback env)."""
    if marker is None:
        return dict(MARKER_MODE) if config.OCR_REASONING_MARKER else dict(legacy)
    if marker:
        return dict(MARKER_MODE)
    return {**legacy, "reasoning_marker": False}


def ingest_mode() -> dict:
    """Ingest transcription (``ocr_ingest`` / ``holding_extract``); before
    #1044 it sent no thinking flag at all."""
    return mode({})


def orientation_mode(marker: bool | None = None) -> dict:
    """The orientation question (``orientation``); before #1044 it sent
    ``thinking=False`` without the marker."""
    return mode({"thinking": False}, marker)


def reocr_pass_mode(marker: bool | None = None) -> dict:
    """Re-OCR / re-read passes, second-pass halves and orientation probe
    readings (``reocr_pass`` / ``reocr_tile`` / ``orientation_probe``).
    ``REOCR_THINKING=on`` (explicit) keeps the pre-#1044 thinking-on request
    in production; the compare's explicit marker wins over it."""
    legacy = {"thinking": False if config.REOCR_THINKING == "off" else None}
    if marker is None and config.REOCR_THINKING == "on":
        return legacy
    return mode(legacy, marker)
