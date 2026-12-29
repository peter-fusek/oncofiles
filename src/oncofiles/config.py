"""Settings loaded from environment variables."""

from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path

from dotenv import load_dotenv

# A child process that got an allowlisted environment must not fill it up again
# from a ``.env`` next to the source (#1618): its parent sets this name.
if os.environ.get("ONCOFILES_NO_DOTENV") != "1":
    load_dotenv()

BASE_DIR = Path(__file__).parent.parent.parent.resolve()
# ONCOFILES_DATA_DIR: optional override (offline tools on a read-only checkout,
# e.g. ``python -m oncofiles.index_diff``); unset = <source root>/data as before
DATA_DIR = Path(os.environ.get("ONCOFILES_DATA_DIR") or BASE_DIR / "data")
DATA_DIR.mkdir(exist_ok=True)

ANTHROPIC_API_KEY: str = os.environ.get("ANTHROPIC_API_KEY", "")
# Cloud AI (Anthropic API) is OFF by default (#618/#699): documents are not sent
# to a cloud model unless the operator opts in explicitly. Having a key is not
# enough — both CLOUD_AI_ENABLED and ANTHROPIC_API_KEY are required.
# Read at call time by cloud_guard.require_cloud_ai().
CLOUD_AI_ENABLED: bool = os.environ.get("CLOUD_AI_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)
DATABASE_PATH: Path = Path(os.environ.get("DATABASE_PATH", str(DATA_DIR / "oncofiles.db")))

# Google Drive (v0.2)
GOOGLE_DRIVE_FOLDER_ID: str = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "")
GOOGLE_CREDENTIALS_BASE64: str = os.environ.get("GOOGLE_CREDENTIALS_BASE64", "")
GOOGLE_APPLICATION_CREDENTIALS: str = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")

# Master kill switch for ALL Google API access — Drive, Gmail, Calendar (#552).
# Set false when the credentials behind them are known-dead (deleted GCP
# project, revoked client) so the app stops hammering APIs that cannot answer.
#
# Prefer this over SYNC_ENABLED=false: SYNC_ENABLED kills the entire
# APScheduler, taking the remaining cleanup jobs and the sync watchdog down
# with it (memory_check and the other #999 lifespan loops run regardless).
# This flag disables only the Google-touching paths, so the MCP server,
# dashboard, DB and local housekeeping keep running normally and the watchdog
# can still report the outage.
GOOGLE_INTEGRATION_ENABLED: bool = os.environ.get("GOOGLE_INTEGRATION_ENABLED", "true").lower() in (
    "true",
    "1",
    "yes",
)

# Gmail + Google Calendar are OFF by default (#618/#699). The privacy text says
# they are not used, and this flag is what makes that true — independently of
# SYNC_ENABLED and of GOOGLE_INTEGRATION_ENABLED (which must stay true so the
# curated pipeline can reach Drive). When false: the gmail/calendar scheduler
# jobs are not registered, no OAuth URL ever requests the gmail/calendar
# scopes, and the Gmail/Calendar MCP tools refuse. Runtime-only env; read at
# call time through ``gmail_calendar_enabled()`` so tests can patch it.
GMAIL_CALENDAR_ENABLED: bool = os.environ.get("GMAIL_CALENDAR_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)
GMAIL_CALENDAR_DISABLED_MESSAGE = "Gmail/Calendar integration is not enabled on this server."


def gmail_calendar_enabled() -> bool:
    """Return the current GMAIL_CALENDAR_ENABLED value (module attr, patchable)."""
    return GMAIL_CALENDAR_ENABLED


# Google OAuth 2.0 (v1.0)
# Local LLM (#565): OpenAI-compatible endpoint on the self-hosted server (LM Studio).
# Used by the curated-folder pipeline for OCR (vision) and classification, so
# document content never leaves the server. Runtime-only env; never buildtime.
LOCAL_LLM_BASE_URL: str = os.environ.get("LOCAL_LLM_BASE_URL", "").rstrip("/")
LOCAL_LLM_API_KEY: str = os.environ.get("LOCAL_LLM_API_KEY", "")
LOCAL_LLM_MODEL: str = os.environ.get("LOCAL_LLM_MODEL", "")
# #1162: per-task model routing. Each is a LiteLLM model alias; empty (default)
# = LOCAL_LLM_MODEL, so every request is unchanged until infra sets one after
# that task's scorecard. Checked against the LiteLLM model list once at startup
# (curated/llm.validate_routes); an unknown alias logs one ERROR and the task
# keeps LOCAL_LLM_MODEL. Runtime-only env; the LOCAL_LLM_ prefix lets the
# re-OCR child inherit them. Per-model slots: LLM_MODEL_SLOTS (llm_lanes).
LOCAL_LLM_MODEL_OCR: str = os.environ.get("LOCAL_LLM_MODEL_OCR", "")
LOCAL_LLM_MODEL_OCR_CHECK: str = os.environ.get("LOCAL_LLM_MODEL_OCR_CHECK", "")
LOCAL_LLM_MODEL_ORIENTATION: str = os.environ.get("LOCAL_LLM_MODEL_ORIENTATION", "")
LOCAL_LLM_MODEL_CLASSIFY: str = os.environ.get("LOCAL_LLM_MODEL_CLASSIFY", "")
LOCAL_LLM_MODEL_EXTRACT_LAB: str = os.environ.get("LOCAL_LLM_MODEL_EXTRACT_LAB", "")
LOCAL_LLM_MODEL_EXTRACT_CLINICAL: str = os.environ.get("LOCAL_LLM_MODEL_EXTRACT_CLINICAL", "")
LOCAL_LLM_MODEL_CHAT: str = os.environ.get("LOCAL_LLM_MODEL_CHAT", "")
# #1353 phase 5: the LOCAL speech-to-text alias for a curated video's audio
# (curated/asr.py, LiteLLM's speech-to-text endpoint). Unlike the other tasks an
# empty value means OFF (never LOCAL_LLM_MODEL, a chat model), and so does an
# alias the model-list check did not confirm.
LOCAL_LLM_MODEL_ASR: str = os.environ.get("LOCAL_LLM_MODEL_ASR", "")
LOCAL_LLM_TIMEOUT_S: float = float(os.environ.get("LOCAL_LLM_TIMEOUT_S", "900"))
# #925: extra hosts LOCAL_LLM_BASE_URL may point at (comma list, case-insensitive),
# beyond loopback / RFC1918 / ULA / host.lima.internal / .local .internal .lan.
# Runtime-only env; checked by curated/llm.base_url_refusal before every request.
LOCAL_LLM_ALLOWED_HOSTS: str = os.environ.get("LOCAL_LLM_ALLOWED_HOSTS", "")
# Re-OCR self-limit (#667): no new document is started while RSS is above this,
# well under the /health hard ceiling (memory_ceiling, #1012).
REOCR_RSS_LIMIT_MB: float = float(os.environ.get("REOCR_RSS_LIMIT_MB", "450"))
# Concurrent vision passes per page in a re-read (#593). 1 = sequential (default);
# 2 needs at least 2 parallel slots in LM Studio (infra setting).
REOCR_PARALLEL_PASSES: int = int(os.environ.get("REOCR_PARALLEL_PASSES", "1"))
# Render resolution of the two vision passes (#593), split by path. Defaults are
# the values used since #660: pass 1 at 150 dpi, pass 2 at 220 dpi; every page is
# still capped at extract.MAX_PAGE_PIXELS. The curation pipeline's first OCR keeps
# extract.RENDER_DPI. Runtime env; the re-OCR child inherits REOCR_* and REREAD_*.
# Re-OCR rewrite path (curated_reocr: its transcript is written to Drive). DO NOT
# LOWER without a separate measurement of that path's output quality.
REOCR_DPI: int = int(os.environ.get("REOCR_DPI", "150"))
REOCR_SECOND_PASS_DPI: int = int(os.environ.get("REOCR_SECOND_PASS_DPI", "220"))
# Verify-only re-read (#678: nothing written, it only confirms Cowork-era values).
# The A/B knob for #593 T3.
REREAD_DPI: int = int(os.environ.get("REREAD_DPI", "150"))
REREAD_SECOND_PASS_DPI: int = int(os.environ.get("REREAD_SECOND_PASS_DPI", "220"))
# How the second vision pass sees the page (#883), both paths: 2 (default) = two
# overlapping halves (top, bottom), one call each, so the model server cannot hand
# both passes the same downscaled image; 1 = the whole page (pre-#883, rollback
# knob only: in production that made pass 2 a copy of pass 1). Other values → 2.
REOCR_SECOND_PASS_TILES: int = (
    1 if os.environ.get("REOCR_SECOND_PASS_TILES", "2").strip() == "1" else 2
)
# Second-pass policy (#593): "fixed2" (default) reads every page twice; "adaptive"
# skips the second pass only where it provably cannot change what is confirmed
# (see reocr._vision_passes); verification semantics never loosen.
REOCR_PASSES_MODE: str = os.environ.get("REOCR_PASSES_MODE", "fixed2").strip().lower()
# Model reasoning for re-OCR / re-read transcription. Unset ("auto", default
# since #1044): follow LOCAL_LLM_OCR_REASONING_MARKER below (thinking off
# through the reasoning marker). "on" (explicit): rollback for the re-OCR passes
# only, the model's own thinking and no marker (the pre-#1044 request). "off":
# thinking off. Transcription only; classification and extraction unaffected.
REOCR_THINKING: str = os.environ.get("REOCR_THINKING", "auto").strip().lower()
# OCR reasoning marker (#1044, curated/ocr_mode.py): every OCR call (ingest,
# orientation question and probes, re-OCR passes and halves; the near-empty
# retry always did) is sent with thinking off through the #770 reasoning marker,
# per call. "false" = rollback to the pre-#1044 requests of every OCR caller.
# Default true; only the exact value "false" turns it off. The LOCAL_LLM_ prefix
# lets the re-OCR child inherit it. Needs the LM Studio Prompt Template rule.
OCR_REASONING_MARKER: bool = (
    os.environ.get("LOCAL_LLM_OCR_REASONING_MARKER", "true").strip().lower() != "false"
)
# Page orientation before vision OCR (#609, curated/orientation.py), ingest and
# re-OCR (#882): "prefilter" (default) honours an explicit EXIF / PDF rotation
# and takes a portrait page without one as upright, asking the local model only
# for landscape / near-square pages and for a prefilter page whose first reading
# looks doubtful; "always" asks the model for every page (the #609 behaviour);
# "off" reads every page as it is. Unknown values → "prefilter" with a warning
# (orientation.mode). The LOCAL_LLM_ prefix lets the re-OCR child inherit it.
OCR_ORIENTATION: str = os.environ.get("LOCAL_LLM_OCR_ORIENTATION", "prefilter").strip().lower()
# Turned stamps get their own OCR marker (maintainer 2026-12-02): a stamp,
# signature, logo or code printed at an angle is written ``[rotated stamp]``,
# never a review; sideways TEXT stays ``[rotated region]`` (review). Runtime
# env, default off (the OCR request is byte-identical); only the exact value
# ``true`` turns it on. The ``LOCAL_LLM_`` prefix reaches the re-OCR child.
OCR_STAMP_MARKER: bool = os.environ.get("LOCAL_LLM_OCR_STAMP_MARKER", "").strip().lower() == "true"
# Visit transcripts named by a recording app with month and day only
# ("12-02 Title.txt"): the year is taken from the file's own time, but only
# when exactly one reading of the two numbers falls within the last
# ``transcript.NAME_MD_MAX_AGE_DAYS`` days before it (maintainer request
# 2026-12-08, curated/transcript.py). Default on; only the exact value
# ``false`` turns it off (such a file then waits with ``transcript_no_date``).
TRANSCRIPT_NAME_MONTH_DAY: bool = (
    os.environ.get("CURATED_TRANSCRIPT_NAME_MONTH_DAY", "true").strip().lower() != "false"
)
# A visit transcript with no date in its name or first line takes the day of
# the recording as its file's own Drive time shows it, in Europe/Bratislava
# (maintainer decision 2026-12-17: "deň nahrávky"), flagged, never later than
# today. Default on; only the exact value ``false`` turns it off (such a file
# then waits with ``transcript_no_date``).
TRANSCRIPT_FILE_DAY: bool = (
    os.environ.get("CURATED_TRANSCRIPT_FILE_DAY", "true").strip().lower() != "false"
)
# A rotated region is read with the page turned (maintainer request 2026-12-08,
# curated/turned_read.py): an ingest page whose reading holds ``[rotated region]``
# is read again turned by 90 / 270 (and 180) degrees by the same local model, and
# the new text goes into a ``[turned text]`` block instead of a review. Default
# on; only the exact value ``false`` turns it off (then every request and
# sidecar is the ocr-v6 one). Only pages that would go to review are read again.
OCR_TURNED_READ: bool = (
    os.environ.get("LOCAL_LLM_OCR_TURNED_READ", "true").strip().lower() != "false"
)
# Stricter handwriting rule (#1096): the OCR prompt says that only a page whose
# MAIN text is handwritten is '[handwritten]' (a signature, initials, a short
# note or a stamp never count; typewriter / monospace is print), and a long,
# readable page the model still flagged is recorded as
# ``handwritten_doubtful_pages`` instead of trusted (``extract.handwriting_doubtful``).
# Runtime env, default off (the OCR request and every sidecar are byte-identical);
# only the exact value ``true`` turns it on. The ``LOCAL_LLM_`` prefix reaches
# the re-OCR child. Bench first: ``curated_reocr_compare(ocr_prompt="handwriting")``.
OCR_STRICT_HANDWRITING: bool = (
    os.environ.get("LOCAL_LLM_OCR_STRICT_HANDWRITING", "").strip().lower() == "true"
)
# #1516 (maintainer 2026-12-20, LLM-first): the local OCR model sometimes writes
# a look-alike letter of another script (a Cyrillic one) inside a Slovak word.
# ``OCR_SCRIPT_RULE`` adds one sentence to the OCR prompt (the recorded OCR
# version gets ``+script``); ``OCR_SCRIPT_RETRY`` has the same model read a page ONCE more
# when its reading holds a word mixing scripts (``extract.retry_mixed_script``:
# the reading with fewer such words stands; code never changes a letter).
# Runtime env, default off (every request and sidecar byte-identical); only the
# exact value ``true`` turns them on; ``LOCAL_LLM_`` reaches the re-OCR child.
# Bench first: ``curated_reocr_compare(ocr_prompt="script" | "script-retry")``.
OCR_SCRIPT_RULE: bool = os.environ.get("LOCAL_LLM_OCR_SCRIPT_RULE", "").strip().lower() == "true"
OCR_SCRIPT_RETRY: bool = os.environ.get("LOCAL_LLM_OCR_SCRIPT_RETRY", "").strip().lower() == "true"
# Word-level agreement in the two-pass re-OCR guard (#1096): with ``true`` a
# first-pass line is also marked ``[?]`` when one of its words (letters only,
# at least ``reocr.WORD_AGREE_MIN_LEN``) is missing from the second pass's
# reading of the same page, not only when a number is. Runtime env, default
# off; only the exact value ``true`` turns it on (the ``REOCR_`` prefix reaches
# the child). Every re-read reports the counts either way (``word_flag_lines``),
# so ``curated_reocr_compare`` measures it before the switch.
REOCR_WORD_AGREEMENT: bool = os.environ.get("REOCR_WORD_AGREEMENT", "").strip().lower() == "true"


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "").strip() or default))
    except ValueError:
        return default


def _env_share(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return default if value != value else min(1.0, max(0.0, value))  # NaN → default


# Per-page fallback of a DIFFERENT check reader (the compare's second reader
# or ``LOCAL_LLM_MODEL_OCR_CHECK``): a page whose pass 1 has at least
# OCR_CHECK_MIN_NUMBERS number tokens of which the check reading confirms a
# share below OCR_CHECK_MIN_CONFIRM (clamped to [0, 1]) has its pass 2 read once
# more by the pass-1 model's halves (``reocr._vision_passes``). Runtime env; both
# exact names are on the re-OCR child's allowlist. No effect while pass 2 uses
# the pass-1 model (production default).
OCR_CHECK_MIN_NUMBERS: int = _env_int("OCR_CHECK_MIN_NUMBERS", 4)
OCR_CHECK_MIN_CONFIRM: float = _env_share("OCR_CHECK_MIN_CONFIRM", 0.6)
# Guard profile for re-OCR of Tesseract-era sidecars (#831): the old Tesseract
# text is not a trustworthy baseline, so its lost numbers / lab values / words
# are reported but do not stop a rewrite (reocr.guard_profile). "false" restores
# the standard guards for every document. Runtime env, read at call time.
REOCR_TESSERACT_PROFILE: bool = os.environ.get(
    "REOCR_TESSERACT_PROFILE", "true"
).strip().lower() not in ("false", "0", "no", "off")
# Qwen soft switch (#689): LM Studio ignores chat_template_kwargs.enable_thinking
# for the Qwen3.x MLX model, so with thinking=False llm.chat also puts "/no_think"
# into the last user message. "false" sends only the kwarg.
LLM_NO_THINK_SOFT_SWITCH: bool = os.environ.get("LLM_NO_THINK_SOFT_SWITCH", "true").lower() in (
    "true",
    "1",
    "yes",
)
# Context length LM Studio loads the model with (central macmini setting).
# Change it together with LM Studio, or prompts + budgets overflow (#601).
LOCAL_LLM_CONTEXT_WINDOW: int = int(os.environ.get("LOCAL_LLM_CONTEXT_WINDOW", "32768"))
# LLM-first fact extraction (#714), phase 2a: SHADOW mode only. The MCP tool
# curated_llm_extract_preview runs the local-model extractor + the generic
# verifier on stored page text and reports agreement with the stored rule
# facts (keys and counts only). It writes nothing, so it is enabled by
# default; LLM_EXTRACT_SHADOW_DISABLED=true is the off-switch.
LLM_EXTRACT_SHADOW_DISABLED: bool = (
    os.environ.get("LLM_EXTRACT_SHADOW_DISABLED", "false").strip().lower() == "true"
)
# Model reasoning for the text extractor: "off" (default; the page text is
# short and the answer is a copy job) or "on".
LLM_EXTRACT_THINKING: str = os.environ.get("LLM_EXTRACT_THINKING", "off").strip().lower()
# Sampling of both LLM extractors (#767): "qwen" (default since #773, the
# Qwen3 model-card profiles measured in scorecard rows 132/133) or "greedy"
# (temperature 0, the pre-#773 extractor request; greedy decoding makes Qwen3
# models loop, especially with thinking off). Any other value is treated as
# "qwen". Re-OCR and classification are not affected.
LLM_EXTRACT_SAMPLING: str = os.environ.get("LLM_EXTRACT_SAMPLING", "qwen").strip().lower()
# Curated classification request (#926, merged switched off): "v1" (default,
# the request before #926: no explicit reasoning, temperature 0, /no_think, no
# worked examples) or "v2" (reasoning on + CURATED_CLASSIFY_SAMPLING + worked
# examples). Unknown values → "v1" + a warning. Runtime env only.
CURATED_CLASSIFY_PROMPT: str = os.environ.get("CURATED_CLASSIFY_PROMPT", "v1").strip().lower()
# Sampling of the curated classification call under CURATED_CLASSIFY_PROMPT=v2
# (#926, which asks with thinking on): "thinking" (default, the Qwen3.8 model-card
# thinking profile T 1.0 / top_p 0.95 / top_k 20) or "greedy" (temperature 0,
# the pre-#926 request; rollback only). Unknown values → "thinking" + a warning.
CURATED_CLASSIFY_SAMPLING: str = (
    os.environ.get("CURATED_CLASSIFY_SAMPLING", "thinking").strip().lower()
)
# #770 reasoning marker of the curated CLASSIFICATION call only (classify-only;
# LLM_REASONING_MARKER, re-OCR and the extractors are not affected): "on" =
# classification without reasoning (thinking off + the #770 marker;
# requires the LM Studio Prompt Template rule the extractors rely on), "off" =
# the marker explicitly off, empty (default) = the request's own default,
# unchanged. Unknown values → empty + a warning. The proposal cache key changes
# with it. Runtime env only.
CURATED_CLASSIFY_REASONING_MARKER: str = (
    os.environ.get("CURATED_CLASSIFY_REASONING_MARKER", "").strip().lower()
)
# Answer budget (max_tokens) per page with thinking OFF (#767). A long lab
# page (~40 items) needs well under 4000 tokens. Re-derive it from measured
# data: p95 completion_tokens of the preview reports x 1.5. With thinking ON
# the extractors keep llm.REASONING_BUDGET (reasoning counts into max_tokens).
LLM_EXTRACT_ANSWER_BUDGET: int = int(os.environ.get("LLM_EXTRACT_ANSWER_BUDGET", "4000"))
# Per-request timeout of an extractor call (#767), so a runaway generation
# costs minutes, not the 900 s OCR timeout (LOCAL_LLM_TIMEOUT_S, unchanged).
LLM_EXTRACT_TIMEOUT_S: float = float(os.environ.get("LLM_EXTRACT_TIMEOUT_S", "300"))
# Documents extracted at once by the LLM extraction jobs (clinical preview /
# write, lab shadow, scorecard; #773). Each document's pages stay sequential,
# so N documents hold up to N LM Studio slots at once. Default 1 (one slot,
# the previous behaviour); clamped to 1..3. Raising it needs an infra review
# of the LM Studio slot budget first.
LLM_EXTRACT_PARALLEL_DOCS: int = max(
    1, min(3, int(os.environ.get("LLM_EXTRACT_PARALLEL_DOCS", "1") or "1"))
)
# Proactive page split of both LLM extractors (#773): a page with MORE than
# this many lines is sent as 2 line-boundary chunks before the first call.
# 0 (default) = off: a page is split only after its answer came back
# truncated (finish=length). Worst case per page stays 3 calls either way.
LLM_EXTRACT_SPLIT_LINES: int = int(os.environ.get("LLM_EXTRACT_SPLIT_LINES", "0"))
# Reasoning-off marker (#770): with thinking OFF, llm.chat ends the system
# message with llm.REASONING_OFF_MARKER (and sends no /no_think anywhere); with
# thinking ON / default the system message is sent bare. Works ONLY together
# with the LM Studio Prompt Template rule that maps the marker to
# enable_thinking=false (private RUNBOOK, AI zone). Default OFF: every request
# stays byte-identical to before until that template rule is in place.
LLM_REASONING_MARKER: bool = (
    os.environ.get("LLM_REASONING_MARKER", "false").strip().lower() == "true"
)
# #1137: per-caller telemetry through the LiteLLM proxy. When "true", every
# llm.chat request body gets ``"metadata": {"tags": ["caller:<code>",
# "lane:<lane>"]}`` (codes from llm.CALLERS and llm_lanes.LANES only; never a
# patient id, text or count). LiteLLM consumes ``metadata`` into its SpendLogs
# and does not forward it to the backend. The app cannot tell reliably whether
# LOCAL_LLM_BASE_URL is LiteLLM or LM Studio, so the default is OFF
# (byte-identical request); infra sets it to "true" once LOCAL_LLM_BASE_URL
# points at LiteLLM. Only the exact value "true" turns it on.
LOCAL_LLM_SEND_CALLER_TAGS: bool = (
    os.environ.get("LOCAL_LLM_SEND_CALLER_TAGS", "false").strip().lower() == "true"
)
# Extractor-path default for the #770 marker (#773). Read ONLY by
# curated/llm_extract_call.py (both LLM extractors, previews AND writes), which
# passes it explicitly to every llm.chat call. Default ON: LM Studio ignores
# /no_think for Qwen3.8, so without the marker thinking runs away. Every other
# llm.chat caller (classification, re-OCR, ...) keeps following the global
# LLM_REASONING_MARKER above (default off, byte-identical requests).
# "false" restores the pre-#773 extractor request (/no_think, no marker).
# It works ONLY while the LM Studio Prompt Template of the model holds the
# reasoning-off marker rule (private RUNBOOK): a re-downloaded or updated model
# loses it and the extractors fall back to runaway thinking.
LLM_EXTRACT_REASONING_MARKER: bool = (
    os.environ.get("LLM_EXTRACT_REASONING_MARKER", "true").strip().lower() == "true"
)
# Structured output (json_schema response_format) for the lab shadow
# extractor (#714). Default OFF: with a json_schema grammar Qwen cannot emit
# its empty <think></think> first, so LM Studio files the whole answer under
# reasoning_content, which is never machine-trusted. Without it the answer
# comes back in content and is parsed and validated in Python (as re-OCR, #739).
LLM_EXTRACT_STRUCTURED_OUTPUT: bool = (
    os.environ.get("LLM_EXTRACT_STRUCTURED_OUTPUT", "false").strip().lower() == "true"
)
# Structured output (json_schema response_format) for the clinical extractor
# (#726). Default OFF: with a json_schema grammar Qwen cannot emit its empty
# <think></think> first, so LM Studio files the whole answer under
# reasoning_content, which is never machine-trusted (2026-11-11 prod preview).
# Without it the answer comes back in content and is parsed and validated in
# Python (same as re-OCR, #739).
LLM_CLINICAL_STRUCTURED_OUTPUT: bool = (
    os.environ.get("LLM_CLINICAL_STRUCTURED_OUTPUT", "false").strip().lower() == "true"
)
# Dashboard chat (#1023): POST /api/chat and GET /api/chat/suggestions. OFF by
# default: while false both routes answer the app's unknown-path 404 and the
# dashboard hides the Chat section. Enabling it is an infra/maintainer decision.
CHAT_ENABLED: bool = os.environ.get("CHAT_ENABLED", "false").strip().lower() == "true"
# LLM-first extraction of the non-lab kinds (#726 item 4): diagnoses, biomarkers,
# treatments, procedures, lesion sizes, planned dates. MCP tools
# curated_clinical_extract_preview (dry run) and curated_clinical_extract
# (dry_run=True by default; writes only with dry_run=false and a known DOB).
# LLM_CLINICAL_EXTRACT_DISABLED=true is the off-switch for both.
LLM_CLINICAL_EXTRACT_DISABLED: bool = (
    os.environ.get("LLM_CLINICAL_EXTRACT_DISABLED", "false").strip().lower() == "true"
)
# Exercise programs from visit transcripts (#1353 phase 2): the operator tools
# curated_exercise_extract_preview / curated_exercise_extract (dry run by
# default). LLM_EXERCISE_EXTRACT_DISABLED=true is the off-switch for both.
LLM_EXERCISE_EXTRACT_DISABLED: bool = (
    os.environ.get("LLM_EXERCISE_EXTRACT_DISABLED", "false").strip().lower() == "true"
)
# WRITE path for LLM lab facts (#714 phase 2b for labs, curated_lab_extract with
# dry_run=false). OFF by default: a real run is refused unless this is "true".
# Enabling it is a production configuration change decided by the maintainer,
# after the dry-run agreement scorecard against the rule-parser formats.
LLM_LAB_WRITE_ENABLED: bool = (
    os.environ.get("LLM_LAB_WRITE_ENABLED", "false").strip().lower() == "true"
)
# Model-proposed codes for lab labels no fact_codes alias maps (#814, #1137):
# one extra local model call per document picks a code from a generic
# candidate list, a deterministic check (code exists, unit converts,
# plausible) accepts it, and the fact is coded but ALWAYS unverified
# (``code_proposed_by_model``). OFF by default; only the exact value "true"
# turns it on (``curated.llm_code_proposals``).
LLM_LAB_CODE_PROPOSALS: bool = os.environ.get("LLM_LAB_CODE_PROPOSALS", "") == "true"

GOOGLE_OAUTH_CLIENT_ID: str = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET: str = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_OAUTH_REDIRECT_URI: str = os.environ.get(
    "GOOGLE_OAUTH_REDIRECT_URI", "https://oncofiles.com/oauth/callback"
)

# Cloud transport (v0.4)
MCP_TRANSPORT: str = os.environ.get("MCP_TRANSPORT", "stdio")
MCP_HOST: str = os.environ.get("MCP_HOST", "0.0.0.0")
MCP_PORT: int = int(os.environ.get("MCP_PORT", os.environ.get("PORT", "8000")))
MCP_BEARER_TOKEN: str = os.environ.get("MCP_BEARER_TOKEN", "")

# Zdravomat (maintainer decision 2026-12-03, site_lang.py): the Slovak product
# on its own domain, served by this same app. SK_SITE_URL empty (default) = off,
# one bilingual site exactly as before; production sets https://zdravomat.sk
# once DNS and TLS exist. EN_SITE_URL is the English site (Oncofiles). Runtime
# env, read at call time by site_lang (tests patch these attributes).
SK_SITE_URL: str = os.environ.get("SK_SITE_URL", "").strip().rstrip("/")
EN_SITE_URL: str = os.environ.get("EN_SITE_URL", "").strip().rstrip("/") or "https://oncofiles.com"

# Fair Use Policy (FUP) — free tier document limit per patient. 0 disables it.
MAX_DOCUMENTS_PER_PATIENT: int = int(os.environ.get("MAX_DOCUMENTS_PER_PATIENT", "500"))

# Query ceiling for "every document for this patient" reads (#548).
#
# Deliberately NOT equal to the FUP cap. The cap governs *future inserts*; it
# does not bound rows that already exist — one patient sits at ~296 documents under a
# cap of 200 today. So if a read limit tracked the cap exactly, LOWERING the cap
# would silently truncate reads over existing data. In `_cleanup_orphan_ocr`
# (removed in #734) that meant trashing OCR sidecars for the documents that fell
# outside the window, because anything absent from `expected_ocr_names` was
# treated as an orphan. `max()` makes the ceiling monotonic: it can never drop below either
# the cap or the historical high-water mark, and raising the cap raises it too.
#
# 10_000 also matches the most generous pre-existing literal in the codebase, so
# adopting DOC_QUERY_LIMIT everywhere never *lowers* an existing limit.
# `LIMIT 0` would return no rows, so the `0 = unlimited` cap can't be reused here
# either. Truncation is no longer silent regardless: `list_documents` logs an
# error when a whole-corpus read fills its ceiling (see database/_documents.py).
DOC_QUERY_LIMIT: int = max(MAX_DOCUMENTS_PER_PATIENT, 10_000)

# Lifetime of an MCP OAuth refresh token in days. Each refresh rotates the
# pair and starts a new window, so an active client never hits it.
MCP_REFRESH_TOKEN_TTL_DAYS: int = int(os.environ.get("MCP_REFRESH_TOKEN_TTL_DAYS", "60"))

# #898: an MCP OAuth token is only ever issued to a caller whose Google
# account was bound at /authorize (dashboard session cookie). GET /authorize
# without a session redirects to the sign-in page, and the code exchange
# refuses a code that carries no bound e-mail. Only a single-user / self-hosted
# deployment without Google sign-in may opt out (default off): an unbound token
# then resolves to the no-access sentinel exactly as before #898.
MCP_OAUTH_ALLOW_UNBOUND: bool = os.environ.get(
    "MCP_OAUTH_ALLOW_UNBOUND", "false"
).strip().lower() in ("true", "1", "yes")

# #898 security review: an MCP OAuth client may register / be authorized only
# with one of these EXACT redirect URIs (scheme + host + default port + path,
# no query, no fragment). The vendor hosts are shared and multi-tenant (e.g.
# chatgpt.com also serves custom-GPT action callbacks that any GPT creator
# controls), so a host match is not enough: only the vendors' own MCP
# connector callbacks are listed. Loopback (localhost / 127.0.0.1 / ::1,
# http or https, any port, any path) stays open for desktop and CLI clients.
# MCP_OAUTH_EXTRA_REDIRECT_URIS (comma list of exact URIs) adds more at runtime.
MCP_OAUTH_REDIRECT_URIS: tuple[str, ...] = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chat.openai.com/connector_platform_oauth_redirect",
)
MCP_OAUTH_EXTRA_REDIRECT_URIS: tuple[str, ...] = tuple(
    u.strip() for u in os.environ.get("MCP_OAUTH_EXTRA_REDIRECT_URIS", "").split(",") if u.strip()
)
# First-party names a client_name may contain only when ALL its redirect URIs
# are that vendor's exact callbacks (anti-impersonation on the consent page).
# "oncofiles" and "zdravomat" (its Slovak brand, #1310) belong to no client.
MCP_OAUTH_RESERVED_CLIENT_NAMES: dict[str, tuple[str, ...]] = {
    "claude": (
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    ),
    "anthropic": (
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    ),
    "chatgpt": (
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chat.openai.com/connector_platform_oauth_redirect",
    ),
    "openai": (
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chat.openai.com/connector_platform_oauth_redirect",
    ),
    "oncofiles": (),
    "zdravomat": (),
}

# Sync scheduler (v1.0)
SYNC_INTERVAL_MINUTES: int = int(os.environ.get("SYNC_INTERVAL_MINUTES", "5"))
SYNC_ENABLED: bool = os.environ.get("SYNC_ENABLED", "true").lower() in ("true", "1", "yes")

# Sync staleness watchdog (#552). If a patient with a connected Drive folder
# has had no *completed* sync in this many hours, the pipeline is broken —
# surfaced on /health + /readiness and emailed to the admin. 36h matches
# AI_REPROCESS_MAX_AGE_HOURS and tolerates exactly one missed nightly run
# (23:00 UTC daily) before alerting, so a single blip stays quiet.
SYNC_STALE_ALERT_HOURS: int = int(os.environ.get("SYNC_STALE_ALERT_HOURS", "36"))

# Nightly-only AI pipeline (v5.10.0, #433)
# When AI_NIGHTLY_ONLY=true (default), LLM-touching jobs collapse into one
# CronTrigger at AI_NIGHT_WINDOW_START_UTC and only process new records
# (ai_processed_at IS NULL AND created_at > now - AI_REPROCESS_MAX_AGE_HOURS).
# Setting AI_NIGHTLY_ONLY=false restores the legacy 5-min interval + 4 nightly
# sweep jobs — rollback knob.
AI_NIGHTLY_ONLY: bool = os.environ.get("AI_NIGHTLY_ONLY", "true").lower() in (
    "true",
    "1",
    "yes",
)
AI_NIGHT_WINDOW_START_UTC: int = int(os.environ.get("AI_NIGHT_WINDOW_START_UTC", "23"))
AI_NIGHT_WINDOW_END_UTC: int = int(os.environ.get("AI_NIGHT_WINDOW_END_UTC", "3"))
DAILY_AI_DOC_CAP: int = int(os.environ.get("DAILY_AI_DOC_CAP", "20"))
AI_REPROCESS_MAX_AGE_HOURS: int = int(os.environ.get("AI_REPROCESS_MAX_AGE_HOURS", "36"))
# Inline AI enhance timeout. 60s strands scanned multi-page PDFs mid-OCR (#422).
# 180s covers typical 2-4 page Vision OCR + Haiku classify/metadata/summary.
# Tune up if larger scanned files hit the wall; tune down if memory pressure
# dominates (longer timeout = more time per-doc for leaked buffers to accumulate).
ENHANCE_TIMEOUT_S: float = float(os.environ.get("ENHANCE_TIMEOUT_S", "180"))
ENABLE_INTEGRITY_CHECK: bool = os.environ.get("ENABLE_INTEGRITY_CHECK", "false").lower() in (
    "true",
    "1",
    "yes",
)
# One-off validation trigger: fire the full nightly AI pipeline ~2 min after boot.
# Use after cost-optimizer changes to validate end-to-end without waiting for the
# next 23:00 UTC slot. Turn off once validated. See #440.
AI_RUN_ON_STARTUP: bool = os.environ.get("AI_RUN_ON_STARTUP", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Gmail + Calendar integration (#104)
GMAIL_ENABLED: bool = os.environ.get("GMAIL_ENABLED", "false").lower() in ("true", "1", "yes")
CALENDAR_ENABLED: bool = os.environ.get("CALENDAR_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)

# GitHub bug reporting
GITHUB_TOKEN: str = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO: str = os.environ.get("GITHUB_REPO", "peter-fusek/oncofiles")
# Dashboard bug reports go ONLY to this repo, and only if GitHub confirms it is
# private (the dashboard shows patient data). No default: unset = disabled (#621).
BUG_REPORT_REPO: str = os.environ.get("BUG_REPORT_REPO", "")


# Dashboard auth — comma-separated admin emails (see all patients)
# Non-admin users can still sign in but only see their own patients.
# DASHBOARD_ALLOWED_EMAILS is the older name, read only while the documented one
# names nobody (unset, empty, only commas); nobody is an admin by default (#1618).
def _email_list(name: str) -> list[str]:
    return [e.strip().lower() for e in os.environ.get(name, "").split(",") if e.strip()]


DASHBOARD_ADMIN_EMAILS: list[str] = _email_list("DASHBOARD_ADMIN_EMAILS") or _email_list(
    "DASHBOARD_ALLOWED_EMAILS"
)

# Self-service onboarding gate (#852). Runtime-only env, read at call time
# through ``oncofiles.onboarding_gate`` so tests can patch these attributes.
#   closed (default) — non-admins cannot create a patient, connect Google for a
#                      patient that has no Google link yet, or set a Drive folder
#   invite           — only the e-mails in ONBOARDING_INVITE_EMAILS (and admins)
#   open             — every signed-in user
# Any other value is treated as ``closed`` (fail closed, warning logged). Legacy
# Drive sync/rename/reconcile triggers are admin-only in EVERY mode until #853.
# Rollback = set ONBOARDING_MODE=closed and restart.
ONBOARDING_MODE: str = os.environ.get("ONBOARDING_MODE", "closed")
ONBOARDING_INVITE_EMAILS: frozenset[str] = frozenset(
    e.strip().lower()
    for e in os.environ.get("ONBOARDING_INVITE_EMAILS", "").split(",")
    if e.strip()
)

# Localization
PREFERRED_LANG: str = os.environ.get("ONCOFILES_PREFERRED_LANG", "sk")

# Logging
LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO")

# Version (single source of truth from pyproject.toml)
try:
    VERSION: str = importlib.metadata.version("oncofiles")
except importlib.metadata.PackageNotFoundError:
    VERSION = "0.0.0-dev"
