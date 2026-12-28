"""Log lines carry ids and codes, never an address, a file or a token label.

``app_log.RedactFilter`` masks e-mail addresses in every handler; these lines
do not pass one in the first place (found in the review of the code scanning
alerts, 2026-12-28).
"""

from __future__ import annotations

import ast
import logging
import time
from pathlib import Path

import oncofiles
from oncofiles import server
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

SRC = Path(oncofiles.__file__).parent
EMAIL = "karol.synthetic@example.invalid"


def test_a_refused_session_never_logs_the_address(monkeypatch, caplog):
    monkeypatch.setattr("oncofiles.server.MCP_BEARER_TOKEN", "synthetic-bearer")
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer")
    caplog.set_level(logging.INFO)
    later, earlier = int(time.time()) + 600, int(time.time()) - 600
    for expiry in (later, earlier):
        token = f"{EMAIL}|{expiry}|{'0' * 16}|{'0' * 32}"
        assert server._verify_session_token(token) is None
    lines = [r.getMessage() for r in caplog.records if "Session token" in r.getMessage()]
    assert len(lines) == 2
    assert all(EMAIL not in line and "karol" not in line for line in lines)


async def test_a_new_token_logs_neither_its_label_nor_its_hash(db: Database, caplog):
    caplog.set_level(logging.INFO)
    await db.create_patient_token(PRIMARY_TEST_UUID, label="Karol Synthetic phone")
    (line,) = [r.getMessage() for r in caplog.records if "Created token" in r.getMessage()]
    assert "Karol" not in line and "hash" not in line


def test_no_log_call_passes_a_bare_email_or_filename():
    """The three expressions this review removed; counts and hashes are fine."""
    found = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if ast.unparse(node.func.value) != "logger":
                continue
            for arg in node.args[1:]:
                if ast.unparse(arg) in ("email", "doc.filename", "raw_pid"):
                    found.append(f"{path.relative_to(SRC)}:{node.lineno} {ast.unparse(arg)}")
    assert found == []
