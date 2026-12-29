"""Child process for one re-OCR read (#667).

Started by ``reocr.reread_isolated`` as ``python -m oncofiles.curated.reocr_child``
with an allowlisted environment: no API keys, OAuth secrets or bearer tokens ever
reach it, and the read runs inside ``local_only`` so no cloud path can open even
by mistake. Drive I/O stays in the parent; the child only gets the file bytes.

Protocol: stdin = one JSON header line (``name``, ``mime``, ``passes``) followed
by the raw file bytes (header may carry ``parallel``,
``second_pass_pages``, ``purpose``, ``routes`` (#1162: the parent's validated
per-task model routes, only when a task is routed) and, for the dry compare
only, ``model``, ``reasoning_marker``, ``ocr_prompt`` and ``second_pass_model``);
stdout = one JSON object (the ``Reread`` fields plus ``peak_rss_mb``, ``peak_vm_mb`` and
``llm_usage``, the child's local-model usage rows for the parent, #1423).
``--probe`` instead reports what the child can see, for tests.
"""

from __future__ import annotations

import json
import os
import resource
import sys
from dataclasses import asdict

from oncofiles.curated.pdf_child import NO_DOTENV

# Exact names and prefixes the child may inherit. An allowlist, so a new
# secret added to the server env can never leak into the child by default.
# LLM_MODEL_SLOTS (#1162): the per-model budgets, so a child's passes on a
# routed model run as concurrently as the parent allows (not a secret).
ENV_ALLOW = {
    "PATH", "HOME", "LANG", "TMPDIR", "TZ", "VIRTUAL_ENV", "SSL_CERT_FILE", "LLM_MODEL_SLOTS",
    "OCR_CHECK_MIN_NUMBERS", "OCR_CHECK_MIN_CONFIRM",  # the check-reader fallback (not secrets)
}  # fmt: skip
ENV_ALLOW_PREFIXES = ("LOCAL_LLM_", "REOCR_", "REREAD_", "LC_", "PYTHON")
SECRET_PROBES = (
    "ANTHROPIC_API_KEY",
    "MCP_BEARER_TOKEN",
    "DASHBOARD_SESSION_SECRET",
    "OAUTH_STATE_SECRET",
    "GOOGLE_CLIENT_SECRET",
)


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if env is None else env
    out = {k: v for k, v in src.items() if k in ENV_ALLOW or k.startswith(ENV_ALLOW_PREFIXES)}
    return {**out, **NO_DOTENV}


def limit_resources() -> None:
    """The PDF child's address-space rule for this process (#1618), never below
    its default: the passes run in threads and each reserves address space. CPU
    time is capped by the parent's own deadline."""
    from oncofiles.curated import pdf_child
    from oncofiles.curated.reocr import CHILD_TIMEOUT_S

    share, _output = pdf_child.current_limits()
    pdf_child._limits(max(share, pdf_child.AS_LIMIT_DEFAULT), cpu_s=CHILD_TIMEOUT_S)


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def _peak_vm_mb() -> float | None:
    """The most address space this process held, what ``RLIMIT_AS`` counts
    (Linux ``VmPeak``; None elsewhere)."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            line = next(row for row in fh if row.startswith("VmPeak:"))
        return round(int(line.split()[1]) / 1024, 1)
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def _marker(value) -> bool | None:
    """The compare's per-job reasoning marker (#1044): a JSON bool, else None."""
    return value if isinstance(value, bool) else None


def _ocr_prompt(value) -> str | None:
    """The compare's per-job OCR prompt (#1059): a known code, else None."""
    from oncofiles.curated.reocr import OCR_PROMPTS

    return value if isinstance(value, str) and value in OCR_PROMPTS else None


def _second_pass_model(value) -> str | None:
    """The compare's per-job second reader (#1076): a valid model id, else None."""
    from oncofiles.curated.llm import model_override_error

    if value is None or model_override_error(value, None) is not None:
        return None
    return value


def main() -> int:
    from oncofiles.cloud_guard import CloudForbiddenError, check_cloud_allowed, local_only

    with local_only("curated re-OCR child"):
        if "--probe" in sys.argv:
            try:
                check_cloud_allowed("probe")
                forbidden = False
            except CloudForbiddenError:
                forbidden = True
            out = {"cloud_forbidden": forbidden,
                   "secrets": [k for k in SECRET_PROBES if k in os.environ],
                   "limits": [resource.getrlimit(resource.RLIMIT_AS)[0],
                              resource.getrlimit(resource.RLIMIT_CPU)[0]]}  # fmt: skip
        else:
            from oncofiles.curated.llm import install_routes
            from oncofiles.curated.reocr import reread

            header = json.loads(sys.stdin.buffer.readline())
            content = sys.stdin.buffer.read()
            # #1162: resolve like the parent (only known tasks / valid ids kept)
            install_routes(header.get("routes"))
            extra = {}
            if (prompt := _ocr_prompt(header.get("ocr_prompt"))) is not None:
                extra["ocr_prompt"] = prompt
            if (second := _second_pass_model(header.get("second_pass_model"))) is not None:
                extra["second_pass_model"] = second
            rr = reread(header["name"], content, header.get("mime") or "",
                        passes=int(header.get("passes", 2)),
                        parallel=int(header.get("parallel", 1)),
                        second_pass_pages=header.get("second_pass_pages"),
                        purpose=header.get("purpose") or "reocr",
                        model=header.get("model") or None,
                        reasoning_marker=_marker(header.get("reasoning_marker")),
                        doc_ref=header.get("doc_ref"), **extra)  # fmt: skip
            from oncofiles import llm_usage

            out = {**asdict(rr), "peak_rss_mb": round(_peak_rss_mb(), 1),
                   "peak_vm_mb": _peak_vm_mb(),
                   # #1423: this process's model calls, folded in by the parent
                   "llm_usage": llm_usage.export_rows()}  # fmt: skip
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    # only in the real child: a limit set in-process would stay on the caller
    limit_resources()
    sys.exit(main())
