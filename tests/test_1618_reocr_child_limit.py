"""The re-OCR child's address-space limit has room for the largest normal read
and a child that hits it ends as a failed document (#1618). Linux only: macOS
does not enforce ``RLIMIT_AS``. The model is a fake server on loopback."""

from __future__ import annotations

import json
import re
import resource
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from oncofiles.curated import pdf_child, reocr
from tests.test_pdf_child_limits import _scan_pdf

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux only"
)

PAGES = 40
MARGIN = 1.5  # measured 2026-12-29: 449 MB for 40 noisy pages, a limit of 1536 MB
TEXT = "Synthetic page text. " * 60


class _Model(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - the stdlib's name
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        message = {"role": "assistant", "content": TEXT}
        body = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture
def model(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "synthetic-model")
    yield
    server.shutdown()
    server.server_close()


def _read(pages: int):
    return reocr.reread_isolated(
        "scan.pdf", _scan_pdf(pages, side=600), "application/pdf", parallel=3, doc_ref=1
    )


def test_the_limit_leaves_a_margin_over_the_largest_read(model, caplog):
    with caplog.at_level("INFO", logger=reocr.logger.name):
        out = _read(PAGES)
    assert not out.error, out.error
    line = next(r.getMessage() for r in caplog.records if "peak address space" in r.getMessage())
    peak = float(re.search(r"address space ([\d.]+) MB", line).group(1))
    limit = pdf_child.AS_LIMIT_DEFAULT / (1024 * 1024)
    assert peak * MARGIN <= limit, line


@pytest.mark.parametrize("megabytes", [100, 150])
def test_a_child_out_of_address_space_is_a_failed_document(model, monkeypatch, megabytes):
    """At the start and in the middle of the work: an error, never a text."""
    real = subprocess.run
    size = megabytes * 1024 * 1024

    def _tight(*args, **kwargs):
        hard = lambda: resource.setrlimit(resource.RLIMIT_AS, (size, size))  # noqa: E731
        return real(*args, preexec_fn=hard, **kwargs)  # noqa: PLW1509

    monkeypatch.setattr(subprocess, "run", _tight)
    out = _read(3)
    assert out.error and not out.pages
