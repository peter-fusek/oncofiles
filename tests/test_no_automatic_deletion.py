"""Lock: nothing deletes or trashes user data on its own (#734).

Maintainer decision 2026-11-11: the 30-day trash purge and every other
background / scheduled / side-effect deletion of user data is removed, not
flagged off. Deleting is something a user asks for through a tool.

Each lock has an allowlist with a one-line reason per entry. The allowlists may
only shrink: an entry whose code is gone fails ``test_*_no_stale_entries``, so
removing a deletion path also removes its permission.

1. SQL: every ``DELETE FROM`` in ``src/oncofiles`` is an allowlisted
   (file, table) pair, and core patient tables are never hard-deleted.
2. Drive / Files API: every deletion call site (``trash_file``,
   ``trash_canary``, ``.delete(``, ``body={"trashed": True}``) is an
   allowlisted (file, function) pair.
3. Document trash: every call that moves a document to the Oncofiles trash
   (``delete_document`` / ``delete_document_by_file_id``) is an allowlisted
   (file, function) pair.
4. Scheduler: jobs are discovered by AST in every module (``add_job``,
   ``@scheduled_job``, ``create_task`` in ``lifespan``). No job, nor any
   function it reaches by name (same module or ``from oncofiles.x import``),
   references a deletion helper or hard-deletes a table outside the technical
   allowlist, except allowlisted reachable paths. Synthetic jobs prove it fails.
5. Machine-fact re-extraction soft-deletes ``clinical_records`` with an audit
   row; core tables are never hard-deleted or rewritten via ``REPLACE INTO``.
6. Local files: every ``os.remove`` / ``os.unlink`` / ``os.rmdir`` /
   ``<path>.unlink()`` / ``<path>.rmdir()`` call site is an allowlisted
   (file, function) pair; ``shutil.rmtree`` / ``os.removedirs`` never appear.
   The #950 quarantine purge (maintainer decision 2026-11-22, RUNBOOK
   lifecycle) is the only one that removes stored user files on a schedule.
   The #1022 chat history retention (maintainer decision 2026-11-28, RUNBOOK
   lifecycle) is the only job that soft-deletes (90 days -> trash) and purges
   (30 days later: the encrypted text NULLed, the row kept) user data; it
   never hard-deletes a row and ships with ``CHAT_RETENTION_MODE=off``.
   The same loop hard-deletes the #1049 per-turn chat trace after 7 days
   (maintainer decision 2026-11-29, /privacy: 7-day debug trace), the one
   allowlisted delete of ``chat_turn_traces``.
7. The #856 erasure of a patient on request (``patient_erasure``, operator
   tool ``erase_patient``) is the one user-invoked hard delete of a patient's
   rows, core tables included: its registry-built ``DELETE FROM {table}`` is
   the only dynamic delete, its file helpers have one caller, and no job may
   reach any of it.

This is the single hard-DELETE allowlist; #723 (PR #732) merged its own lock
into it: treatment_events and conversation_entries are soft-deleted and listed
in ``NEVER_HARD_DELETED``.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"

# SQL keyword in any case; table names are lower snake_case, which skips prose
# such as "# Delete from Files API".
DELETE_RE = re.compile(r"(?i:DELETE\s+FROM)\s+([a-z_][a-z0-9_]*)\b")

# ── 1. SQL hard deletes ──────────────────────────────────────────────────

# (file relative to src/oncofiles, table) -> reason. May only shrink.
SQL_DELETE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("persistent_oauth.py", "mcp_oauth_tokens"): (
        "revoked / rotated OAuth token, and the oauth_token_cleanup job's "
        "delete_expired_oauth_tokens (credential)"
    ),
    ("persistent_oauth.py", "mcp_oauth_rotated_tokens"): (
        "oauth_token_cleanup: digests of refresh tokens exchanged 90 days ago (credential, #1618)"
    ),
    ("account_erasure.py", "account_preferences"): (
        "user-invoked erasure on request: the erased person's account has no record left "
        "(#1618, maintainer decision 2026-12-30)"
    ),
    ("account_erasure.py", "newsletter_subscribers"): (
        "user-invoked erasure on request: the erased person's waitlist address "
        "(#1618, maintainer decision 2026-12-30)"
    ),
    ("session_revocation.py", "session_revocations"): "expired logout denylist rows (auth state)",
    ("server.py", "prompt_log"): "prompt_log_cleanup: 90-day AI telemetry retention (#734 open)",
    ("dashboard_audit.py", "dashboard_access_log"): (
        "dashboard_access_log_retention: maintainer decision 2026-11-16 (#868): access log "
        "telemetry, 90-day retention; no patient documents or facts"
    ),
    (
        "database/_documents.py",
        "document_pages",
    ): "delete_ocr_pages: OCR cache reset right before it is rewritten from the current source",
    ("database/_chat_trace.py", "chat_turn_traces"): (
        "delete_expired_chat_traces: the #1049 chat debugging trace, maintainer decision "
        "2026-11-29, /privacy: 7-day debug trace (encrypted, owner only), reached only from "
        "the chat_history_retention loop (CHAT_RETENTION_MODE)"
    ),
    ("database/_ocr_cache.py", "ocr_cache_entries"): (
        "#1137 OCR cache retention, RUNBOOK lifecycle: a reproducible technical cache of "
        "readings already in the Drive sidecar / held pages, deleted once a successful real "
        "run consumed it or after ocr_cache.TTL_DAYS; never a patient document or fact"
    ),
    ("adoption_sql.py", "activity_log"): (
        "adoption_retention: maintainer decision 2026-12-04, #709: raw activity_log rows "
        "deleted after 180 days (tool-call audit telemetry, no documents or facts), reached "
        "only from adoption_retention_iteration (ADOPTION_RETENTION_MODE, default off)"
    ),
    ("adoption_sql.py", "usage_daily"): (
        "adoption_retention: maintainer decision 2026-12-04, #709: daily usage counters "
        "deleted after 13 months (counts only), reached only from "
        "adoption_retention_iteration (ADOPTION_RETENTION_MODE, default off)"
    ),
    ("adoption_sql.py", "llm_usage_daily"): (
        "adoption_retention: #1423, the #709 13-month rule (maintainer decision 2026-12-04) for "
        "the local-model usage rollups (counts only), reached only from "
        "adoption_retention_iteration (ADOPTION_RETENTION_MODE, default off)"
    ),
    ("adoption_sql.py", "llm_usage_system_daily"): (
        "adoption_retention: #1423, the #709 13-month rule for the local-model usage rollups of "
        "no patient (counts only), reached only from adoption_retention_iteration"
    ),
    ("adoption_sql.py", "discovery_daily"): (
        "adoption_retention: #1556, the #709 13-month rule for the AI-channel funnel rollup "
        "(counts and codes only, not patient data), inside delete_expired_llm_usage, reached "
        "only from adoption_retention_iteration"
    ),
    ("database/_operational.py", "oauth_tokens"): (
        "delete_oauth_tokens: the caregiver's Drive disconnect (#856): removes the stored "
        "Google token of one patient (credential cleanup), Drive files untouched"
    ),
}

# The ONE user-invoked erasure of a patient (#856). Its statement is built from
# the data_rights registry (``DELETE FROM {table}``), which DELETE_RE cannot
# read, so dynamic deletes have their own lock: every ``DELETE FROM {`` in
# src/oncofiles is an allowlisted (file, function) pair. May only shrink.
ERASURE_REASON = "user-invoked erasure on request, /privacy §5, maintainer decision 2026-11-19"
DYNAMIC_DELETE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("patient_erasure.py", "_delete_rows_sync"): ERASURE_REASON,
}
DYNAMIC_DELETE_RE = re.compile(r"(?i:DELETE\s+FROM)\s+\{")

# Tables that hold the patient's documents and facts: never hard-deleted.
NEVER_HARD_DELETED = {
    "documents",
    "lab_values",
    "clinical_records",
    "patients",
    # #723: soft delete with deleted_at / deleted_by, restorable for 30 days
    "treatment_events",
    "conversation_entries",
}


def _sql_hard_deletes() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in SRC.rglob("*.py"):
        for m in DELETE_RE.finditer(path.read_text(encoding="utf-8")):
            found.add((path.relative_to(SRC).as_posix(), m.group(1)))
    return found


def test_sql_hard_delete_only_on_allowlist():
    unexpected = _sql_hard_deletes() - set(SQL_DELETE_ALLOWLIST)
    assert not unexpected, (
        "hard DELETE outside the allowlist — user data is soft-deleted on a user's "
        f"request only (#734): {sorted(unexpected)}"
    )


def test_sql_allowlist_no_stale_entries():
    stale = set(SQL_DELETE_ALLOWLIST) - _sql_hard_deletes()
    assert not stale, f"allowlist entries no longer in the code, remove them: {sorted(stale)}"


def test_core_patient_tables_never_hard_deleted():
    """Outside the #856 erasure (below), which is the only path for them."""
    tables = {table for _, table in _sql_hard_deletes()}
    assert not tables & NEVER_HARD_DELETED, sorted(tables & NEVER_HARD_DELETED)


def _dynamic_deletes() -> set[tuple[str, str]]:
    """(file, enclosing function) of every f-string / string with ``DELETE FROM {``."""
    found: set[tuple[str, str]] = set()
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        scopes: list[tuple[ast.AST, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append((node, node.name))
        for fn, name in scopes:
            for node in ast.walk(fn):
                if isinstance(node, ast.JoinedStr):
                    text = "".join(
                        v.value if isinstance(v, ast.Constant) else "{}" for v in node.values
                    )
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    text = node.value
                else:
                    continue
                if DYNAMIC_DELETE_RE.search(text):
                    found.add((rel, name))
        module_text = path.read_text(encoding="utf-8")
        if DYNAMIC_DELETE_RE.search(module_text) and not any(f == rel for f, _ in found):
            found.add((rel, "<module>"))
    return found


def test_dynamic_deletes_only_on_allowlist():
    unexpected = _dynamic_deletes() - set(DYNAMIC_DELETE_ALLOWLIST)
    assert not unexpected, (
        "dynamic DELETE FROM {...} outside the allowlist: only the #856 erasure on request "
        f"builds its delete from the registry: {sorted(unexpected)}"
    )


def test_dynamic_delete_allowlist_no_stale_entries():
    stale = set(DYNAMIC_DELETE_ALLOWLIST) - _dynamic_deletes()
    assert not stale, f"allowlist entries no longer in the code, remove them: {sorted(stale)}"


def test_erasure_deletes_exactly_the_registry_and_covers_the_core_tables():
    """The erasure's tables are the registry's; every core table is in it (the
    #856 erasure is the one place they may be hard-deleted)."""
    from oncofiles import data_rights, patient_erasure

    tables = {r.table for r in data_rights.REGISTRY}
    assert tables >= NEVER_HARD_DELETED
    assert "patient_consents" in tables  # maintainer decision 2026-11-19
    src = (SRC / "patient_erasure.py").read_text(encoding="utf-8")
    assert "for rule in data_rights.REGISTRY:" in src
    assert patient_erasure.ERASURE_REASON == ERASURE_REASON


def test_erasure_helpers_have_one_caller_each():
    """erase_patient only from the operator MCP tool; the file helpers only from
    the erasure; the row delete only inside it."""
    expected = {
        "erase_patient": {"tools/patient.py", "patient_erasure.py"},
        "erase_account": {"tools/patient.py", "account_erasure.py"},
        "erase_items_files": {"patient_erasure.py", "inbound_quarantine.py"},
        "erase_held_file": {"patient_erasure.py"},
        "_delete_rows_sync": {"patient_erasure.py"},
    }
    refs: dict[str, set[str]] = defaultdict(set)
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
            if name in expected:
                refs[name].add(path.relative_to(SRC).as_posix())
    for name, files in expected.items():
        assert refs[name] == files, (name, sorted(refs[name]))


# ── 2 + 3. Drive / Files API deletes and document trash calls ────────────

# (file, enclosing function) -> reason. May only shrink.
DRIVE_DELETE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("gdrive_client.py", "GDriveClient.trash_file"): "Drive trash primitive; callers listed here",
    ("curated/drive_ops.py", "trash_canary"): "curated primitive: trashes only a run's own canary",
    (
        "curated/runner.py",
        "Runner._clear_stale_canary",
    ): "trashes a dead run's canary journal (technical file it created), never a user file",
    ("curated/runner.py", "Runner._write_state"): "a finished run trashes its own canary",
    ("files_api.py", "FilesClient.delete"): "Files API delete primitive; only caller is below",
    (
        "tools/documents.py",
        "delete_document",
    ): "user-invoked delete_document tool: drops the Files API copy, Drive original untouched",
    (
        "tools/hygiene.py",
        "reconcile_gdrive",
    ): "user-invoked tool, dry_run=True by default: trashes legacy/backup folders on request",
    (
        "tools/hygiene.py",
        "repair_gdrive_folder_hygiene",
    ): "user-invoked tool, dry_run=True by default: trashes a folder after all children moved",
}

DOCUMENT_TRASH_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "split.py",
        "split_document",
    ): "split replaces the original row with its parts (Drive original untouched) and rolls "
    "back its own parts on failure; both stay restorable",
    (
        "tools/documents.py",
        "upload_document",
    ): "user-invoked upload that replaces an existing document of the same name",
    ("tools/documents.py", "delete_document"): "user-invoked delete_document tool",
    (
        "tools/curated.py",
        "_index_patient",
    ): "curated read model: hides the mirror row of a file that left the filed folders; "
    "Drive is the source and the row returns when the file does",
}

_DRIVE_TRASH_ATTRS = {"trash_file", "trash_canary", "trash", "emptyTrash", "batchDelete"}
_DOC_TRASH_ATTRS = {"delete_document", "delete_document_by_file_id"}


class _CallSites(ast.NodeVisitor):
    """Collect (file, qualified enclosing function) for deletion call sites."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.stack: list[str] = []
        self.drive: set[tuple[str, str]] = set()
        self.doc_trash: set[tuple[str, str]] = set()

    def _scope(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node)

    def _here(self) -> tuple[str, str]:
        return (self.rel, ".".join(self.stack) or "<module>")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # Attribute, not Call: catches asyncio.to_thread(gdrive.trash_file, ...) too.
        if node.attr in _DRIVE_TRASH_ATTRS:
            self.drive.add(self._here())
        if node.attr in _DOC_TRASH_ATTRS:
            self.doc_trash.add(self._here())
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "delete":
            self.drive.add(self._here())  # Drive / Files API / Calendar .delete(...)
        for kw in node.keywords:
            if kw.arg == "body" and isinstance(kw.value, ast.Dict):
                for key, value in zip(kw.value.keys, kw.value.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "trashed"
                        and isinstance(value, ast.Constant)
                        and value.value is True
                    ):
                        self.drive.add(self._here())
        self.generic_visit(node)


def _call_sites() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    drive: set[tuple[str, str]] = set()
    doc_trash: set[tuple[str, str]] = set()
    for path in SRC.rglob("*.py"):
        visitor = _CallSites(path.relative_to(SRC).as_posix())
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        drive |= visitor.drive
        doc_trash |= visitor.doc_trash
    return drive, doc_trash


def test_drive_deletes_only_on_allowlist():
    unexpected = _call_sites()[0] - set(DRIVE_DELETE_ALLOWLIST)
    assert not unexpected, (
        "Drive / Files API delete or trash outside the allowlist — nothing trashes "
        f"user files on its own (#734): {sorted(unexpected)}"
    )


def test_drive_allowlist_no_stale_entries():
    stale = set(DRIVE_DELETE_ALLOWLIST) - _call_sites()[0]
    assert not stale, f"allowlist entries no longer in the code, remove them: {sorted(stale)}"


def test_document_trash_only_on_allowlist():
    unexpected = _call_sites()[1] - set(DOCUMENT_TRASH_ALLOWLIST)
    assert not unexpected, (
        "document moved to trash outside the allowlist — no automatic dedup or "
        f"auto-trash (#734): {sorted(unexpected)}"
    )


def test_document_trash_allowlist_no_stale_entries():
    stale = set(DOCUMENT_TRASH_ALLOWLIST) - _call_sites()[1]
    assert not stale, f"allowlist entries no longer in the code, remove them: {sorted(stale)}"


# ── 4. Scheduled jobs (discovered, never listed by hand) ─────────────────
#
# Jobs are found by AST in every module under src/oncofiles: each
# ``<anything>.add_job(target, ...)`` call, each ``@<x>.scheduled_job``
# decorator, and each ``create_task`` / ``ensure_future`` inside a ``lifespan``
# function (background loops started at boot). From each job function the
# walker follows every function it references by name — in the same module, or imported with
# ``from oncofiles.<mod> import <fn>`` — and, since #1137, every ``<module>.<fn>``
# call on a module imported with ``from oncofiles.<pkg> import <module>`` — and
# flags any deletion reference. Calls on other objects (``db.foo()``) are not
# followed; locks 1-3 cover those call sites globally.

# Tables a scheduled job may hard-delete from: credentials and telemetry only.
JOB_SQL_ALLOWLIST = {
    # oauth_token_cleanup: credential cleanup; reached from the lifespan loop
    # oauth_cleanup_loop.oauth_token_cleanup_loop (#999), not add_job.
    "mcp_oauth_tokens",
    "mcp_oauth_rotated_tokens",  # same cleanup: digests of exchanged tokens (#1618)
    "prompt_log",
    "session_revocations",
    # dashboard_access_log_retention: maintainer decision 2026-11-16 (#868): access log
    # telemetry, 90-day retention; no patient documents or facts. Reached from the
    # lifespan loop access_log_loop.access_log_retention_loop (#999), not add_job.
    "dashboard_access_log",
}

FORBIDDEN_IN_JOBS = (
    _DRIVE_TRASH_ATTRS
    | _DOC_TRASH_ATTRS
    | {
        "delete",
        "forget_accounts",  # erasure on request only (#1618)
        "erase_account",
        "purge_expired_trash",
        "delete_ocr_pages",
        "delete_treatment_event",
        "delete_conversation_entry",
        "delete_clinical_record",
        "soft_delete_hard_fact",
        "reconcile_gdrive",
        "repair_gdrive_folder_hygiene",
        # #856: user-invoked only (erasure on request, Drive disconnect)
        "erase_patient",
        "erase_items_files",
        "erase_held_file",
        "_delete_rows_sync",
        "delete_oauth_tokens",
        "disconnect_drive",
        # #1022 chat history: the user's delete (never from a job) and the two
        # retention steps (allowlisted below for the retention loop only)
        "soft_delete_chat_conversation",
        "trash_expired_chat_messages",
        "purge_trashed_chat_messages",
        # #1049: the 7-day trace deletion (allowlisted below for the retention loop only)
        "delete_expired_chat_traces",
        # #709: the adoption retention (allowlisted below for its loop only)
        "delete_expired_activity_log",
        "delete_expired_usage_daily",
        "delete_expired_llm_usage",  # #1423, same loop and rule
    }
)

# #1022 retention of the chat history (issue #1022, infra condition: ships off).
CHAT_RETENTION_REASON = (
    "chat history retention, maintainer decision 2026-11-28, RUNBOOK lifecycle: 90 days "
    "-> trash (soft delete), 30 more days -> encrypted text purged (row kept); "
    "CHAT_RETENTION_MODE default off"
)

# #709 adoption retention (ships off: ADOPTION_RETENTION_MODE default off).
ADOPTION_RETENTION_REASON = (
    "maintainer decision 2026-12-04, #709: raw activity_log rows after 180 days and "
    "usage_daily rollups after 13 months (counts / audit telemetry, no documents or facts); "
    "ADOPTION_RETENTION_MODE default off"
)

# (module file, function, reference) reachable from a job -> reason. May only shrink.
JOB_REACHABLE_ALLOWLIST: dict[tuple[str, str, str], str] = {
    (
        "split.py",
        "split_document",
        "delete_document",
    ): "soft delete: original row replaced by its parts (Drive original untouched)",
    (
        "sync.py",
        "sync_from_gdrive",
        "delete_ocr_pages",
    ): "OCR cache of the old content dropped when the Drive file's content changed",
    (
        "tools/curated.py",
        "_index_patient",
        "delete_document",
    ): "soft delete of a curated mirror row whose Drive file left the filed folders",
    (
        "tools/curated.py",
        "_index_patient",
        "delete_ocr_pages",
    ): "curated pages rewritten from the Drive sidecar in the same step",
    (
        "chat_retention.py",
        "chat_retention_iteration",
        "trash_expired_chat_messages",
    ): CHAT_RETENTION_REASON,
    (
        "chat_retention.py",
        "chat_retention_iteration",
        "purge_trashed_chat_messages",
    ): CHAT_RETENTION_REASON,
    (
        "chat_retention.py",
        "chat_retention_iteration",
        "delete_expired_chat_traces",
    ): "maintainer decision 2026-11-29, /privacy: 7-day debug trace (#1049)",
    (
        "adoption_retention.py",
        "adoption_retention_iteration",
        "delete_expired_activity_log",
    ): ADOPTION_RETENTION_REASON,
    (
        "adoption_retention.py",
        "adoption_retention_iteration",
        "delete_expired_usage_daily",
    ): ADOPTION_RETENTION_REASON,
    (
        "adoption_retention.py",
        "adoption_retention_iteration",
        "delete_expired_llm_usage",
    ): ADOPTION_RETENTION_REASON + " (#1423: also the local-model usage rollups, 13 months)",
    (
        "curated/clinical_store.py",
        "_soft_delete_planned",
        "soft_delete_hard_fact",
    ): "maintainer decision 2026-12-04, #1137: the automatic post-filing extraction "
    "re-extracts a document; it soft-deletes only that document's own unprotected "
    "llm-clinical rows (never verified or corrected ones, nor their parents), with the "
    "reason in deleted_by; AUTO_EXTRACT_ENABLED default off",
}

REMOVED_JOB_IDS = {"trash_cleanup", "empty_folder_cleanup"}


def _module_name(rel: str) -> str:
    parts = rel[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["oncofiles", *parts])


class _Module:
    def __init__(self, rel: str, tree: ast.Module) -> None:
        self.rel = rel
        self.tree = tree
        self.funcs: dict[str, list[ast.AST]] = defaultdict(list)
        self.imports: dict[str, tuple[str, str]] = {}  # alias -> (module, name)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.funcs[node.name].append(node)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and (node.module or "").startswith("oncofiles")
            ):
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = (node.module, alias.name)


def _load_modules(sources: dict[str, str] | None = None) -> dict[str, _Module]:
    if sources is None:
        sources = {
            p.relative_to(SRC).as_posix(): p.read_text(encoding="utf-8") for p in SRC.rglob("*.py")
        }
    return {_module_name(rel): _Module(rel, ast.parse(text)) for rel, text in sources.items()}


def _job_registrations(mod: _Module) -> tuple[set[str], set[str]]:
    """(root function names, job ids) registered in one module."""
    roots: set[str] = set()
    ids: set[str] = set()
    for node in ast.walk(mod.tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_job"
        ):
            target = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg == "func":
                    target = kw.value
                if kw.arg == "id" and isinstance(kw.value, ast.Constant):
                    ids.add(kw.value.value)
            if isinstance(target, (ast.Name, ast.Lambda, ast.Call, ast.Attribute)):
                # Name: the job; Lambda / functools.partial(...): every name inside.
                roots |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
                roots |= {n.attr for n in ast.walk(target) if isinstance(n, ast.Attribute)}
            else:  # make an unparseable job loud, not invisible
                raise AssertionError(f"{mod.rel}: unrecognised add_job target")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "lifespan":
            # Background loops started at boot (e.g. the curated nightly loop).
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr in {"create_task", "ensure_future"}
                ):
                    roots |= {n.id for n in ast.walk(call) if isinstance(n, ast.Name)}
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                call = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(call, ast.Attribute) and call.attr == "scheduled_job":
                    roots.add(node.name)
    return roots, ids


def _job_offenders(modules: dict[str, _Module]) -> list[tuple[str, str, str]]:
    todo: list[tuple[str, str]] = []
    for name, mod in modules.items():
        todo.extend((name, root) for root in _job_registrations(mod)[0])
    seen: set[tuple[str, str]] = set()
    offenders: set[tuple[str, str, str]] = set()
    while todo:
        mod_name, fn_name = todo.pop()
        mod = modules.get(mod_name)
        if (mod_name, fn_name) in seen or mod is None:
            continue
        seen.add((mod_name, fn_name))
        if fn_name not in mod.funcs:
            if fn_name in mod.imports:  # re-export / module-level alias
                todo.append(mod.imports[fn_name])
            continue
        for fn in mod.funcs[fn_name]:
            for node in ast.walk(fn):
                ref = None
                if isinstance(node, ast.Attribute):
                    ref = node.attr
                    # #1137: ``<module>.<fn>()`` on an imported oncofiles module
                    if isinstance(node.value, ast.Name) and node.value.id in mod.imports:
                        src_mod, src_name = mod.imports[node.value.id]
                        if f"{src_mod}.{src_name}" in modules:
                            todo.append((f"{src_mod}.{src_name}", node.attr))
                elif isinstance(node, ast.Name):
                    ref = node.id
                    if ref in mod.funcs:
                        todo.append((mod_name, ref))
                    elif ref in mod.imports:
                        todo.append(mod.imports[ref])
                if ref in FORBIDDEN_IN_JOBS:
                    offenders.add((mod.rel, fn_name, ref))
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for m in DELETE_RE.finditer(node.value):
                        if m.group(1) not in JOB_SQL_ALLOWLIST:
                            offenders.add((mod.rel, fn_name, f"DELETE FROM {m.group(1)}"))
    return sorted(offenders)


def test_scheduler_roots_are_found():
    """Guard the guard: discovery must see the real job functions."""
    roots, ids = _job_registrations(_load_modules()["oncofiles.server"])
    assert {"_run_sync", "_run_prompt_log_cleanup", "_startup_catchup"} <= roots
    assert "prompt_log_cleanup" in ids
    # #999: lifespan loops are roots too (create_task inside lifespan)
    assert {"oauth_token_cleanup_loop", "access_log_retention_loop"} <= roots
    assert "chat_retention_loop" in roots  # #1022
    assert "adoption_retention_loop" in roots  # #709


def test_removed_jobs_are_not_registered():
    ids: set[str] = set()
    for mod in _load_modules().values():
        ids |= _job_registrations(mod)[1]
    assert not ids & REMOVED_JOB_IDS, sorted(ids & REMOVED_JOB_IDS)
    server_text = (SRC / "server.py").read_text(encoding="utf-8")
    for job_id in REMOVED_JOB_IDS:  # also gone from the /readiness + dashboard job list
        assert f'"{job_id}"' not in server_text, job_id


def test_scheduled_jobs_never_delete_user_data():
    offenders = [o for o in _job_offenders(_load_modules()) if o not in JOB_REACHABLE_ALLOWLIST]
    assert not offenders, f"scheduled job deletes user data (#734): {offenders}"


def test_job_reachable_allowlist_no_stale_entries():
    stale = set(JOB_REACHABLE_ALLOWLIST) - set(_job_offenders(_load_modules()))
    assert not stale, f"allowlist entries no longer reachable, remove them: {sorted(stale)}"


# ── 4b. The scheduler lock catches a synthetic new job ──────────────────

_SYNTH_HELPER = """
from oncofiles.gdrive_client import GDriveClient

def tidy_drive(gdrive, file_id):
    gdrive.trash_file(file_id)

async def tidy_db(db):
    await db.db.execute("DELETE FROM documents WHERE deleted_at IS NOT NULL")
"""


def _synthetic(job_source: str) -> dict[str, _Module]:
    return _load_modules({"synth_helpers.py": _SYNTH_HELPER, "synth_jobs.py": job_source})


def test_synthetic_job_calling_cross_module_trash_fails_the_lock():
    job = """
from oncofiles.synth_helpers import tidy_drive

def start(scheduler, gdrive):
    async def _run_new_cleanup():
        tidy_drive(gdrive, "x")

    scheduler.add_job(_run_new_cleanup, "cron", id="new_cleanup")
"""
    assert ("synth_helpers.py", "tidy_drive", "trash_file") in _job_offenders(_synthetic(job))


def test_synthetic_lambda_job_with_hard_delete_fails_the_lock():
    job = """
from oncofiles.synth_helpers import tidy_db

def start(scheduler, db):
    scheduler.add_job(lambda: tidy_db(db), "interval", id="purge_again")
"""
    offenders = _job_offenders(_synthetic(job))
    assert ("synth_helpers.py", "tidy_db", "DELETE FROM documents") in offenders


def test_synthetic_decorated_job_calling_soft_delete_fails_the_lock():
    job = """
@sched.scheduled_job("cron", hour=3)
async def nightly_dedup(db, doc):
    await db.delete_document(doc.id)
"""
    assert ("synth_jobs.py", "nightly_dedup", "delete_document") in _job_offenders(_synthetic(job))


def test_synthetic_job_calling_a_helper_through_its_module_fails_the_lock():
    """#1137: ``from oncofiles import synth_helpers`` + ``synth_helpers.tidy_drive()``."""
    job = """
from oncofiles import synth_helpers

def start(scheduler, gdrive):
    async def _run_new_cleanup():
        synth_helpers.tidy_drive(gdrive, "x")

    scheduler.add_job(_run_new_cleanup, "cron", id="new_cleanup")
"""
    assert ("synth_helpers.py", "tidy_drive", "trash_file") in _job_offenders(_synthetic(job))


def test_synthetic_harmless_job_passes():
    job = """
def start(scheduler, db):
    async def _ping():
        await db.db.execute("DELETE FROM prompt_log WHERE 0")

    scheduler.add_job(_ping, "interval", id="ping")
"""
    assert _job_offenders(_synthetic(job)) == []


# ── 5. Machine-fact re-extraction is a soft delete ──────────────────────

# Tables never rewritten by INSERT OR REPLACE / REPLACE INTO (which deletes the
# old row). lab_values deliberately uses an idempotent upsert keyed on
# (document_id, parameter) and is not listed here.
REPLACE_RE = re.compile(r"(?i:REPLACE\s+INTO)\s+([a-z_][a-z0-9_]*)\b")
NEVER_REPLACED = {"documents", "clinical_records", "patients"}


def test_core_tables_never_replaced():
    found = {
        m.group(1)
        for path in SRC.rglob("*.py")
        for m in REPLACE_RE.finditer(path.read_text(encoding="utf-8"))
    }
    assert not found & NEVER_REPLACED, sorted(found & NEVER_REPLACED)


async def test_replace_document_facts_soft_deletes_with_audit(db):
    from tests.helpers import PRIMARY_TEST_UUID, make_doc

    doc = await db.insert_document(make_doc(file_id="f_facts"), patient_id=PRIMARY_TEST_UUID)
    fact = {"category": "lab", "occurred_at": "2027-03-01", "label": "Invented", "value_num": 1.0}
    await db.replace_document_facts(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, facts=[fact], extracted_by="test-a"
    )
    res = await db.replace_document_facts(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, facts=[fact], extracted_by="test-b"
    )
    assert res["removed"] == 1 and res["added"] == 1

    async with db.db.execute(
        "SELECT id, deleted_at FROM clinical_records WHERE source_document_id = ? ORDER BY id",
        (doc.id,),
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert len(rows) == 2  # the old row is still there
    assert rows[0]["deleted_at"] is not None and rows[1]["deleted_at"] is None

    async with db.db.execute(
        "SELECT action FROM clinical_record_audit WHERE record_id = ? ORDER BY id",
        (rows[0]["id"],),
    ) as cur:
        assert [r["action"] for r in await cur.fetchall()] == ["create", "delete"]


# ── 6. Local file deletes ───────────────────────────────────────────────

# (file, enclosing function) -> reason. May only shrink.
LOCAL_DELETE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("pre_store.py", "_prune"): (
        "pre-store DB safety copies (technical artifact): keeps the newest KEEP, removes "
        "exact pattern-matched older copy filenames; erase copies also once older than 30 "
        "days (maintainer decision 2026-11-26, erase copies honour the 30-day erasure "
        "promise; RUNBOOK lifecycle; also run by the daily pre_store_erase_retention "
        "lifespan loop, erase_retention.py, independent of SYNC_ENABLED)"
    ),
    ("pre_store.py", "make_copy"): "removes only the partial copy this call created on failure",
    ("inbound_quarantine.py", "_purge_item_files"): (
        "quarantine purge, maintainer decision 2026-11-22, RUNBOOK lifecycle: only the "
        "<n>.bin files of one rejected/expired item after the 30-day trash (approved copies "
        "only with QUARANTINE_PURGE_APPROVED) and then that item's empty directory; the row "
        "stays 'purged'"
    ),
    ("patient_erasure.py", "erase_held_file"): ERASURE_REASON
    + ": one checked <uuid>.bin of the erased trial patient",
}

_LOCAL_DELETE_ANY_RECEIVER = {"unlink", "rmdir"}  # os.x(...) or Path.x()
_LOCAL_DELETE_OS = {"remove"}  # only os.remove (list.remove / set.remove are not deletes)
_LOCAL_DELETE_NEVER = {"rmtree", "removedirs"}


class _LocalDeletes(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.stack: list[str] = []
        self.sites: set[tuple[str, str]] = set()
        self.never: set[tuple[str, str]] = set()

    def _scope(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node)

    def _here(self) -> tuple[str, str]:
        return (self.rel, ".".join(self.stack) or "<module>")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # Attribute, not Call: catches asyncio.to_thread(os.remove, ...) too.
        receiver = node.value.id if isinstance(node.value, ast.Name) else None
        if node.attr in _LOCAL_DELETE_NEVER:
            self.never.add(self._here())
        elif node.attr in _LOCAL_DELETE_ANY_RECEIVER or (
            node.attr in _LOCAL_DELETE_OS and receiver == "os"
        ):
            self.sites.add(self._here())
        self.generic_visit(node)


def _local_deletes() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    sites: set[tuple[str, str]] = set()
    never: set[tuple[str, str]] = set()
    for path in SRC.rglob("*.py"):
        visitor = _LocalDeletes(path.relative_to(SRC).as_posix())
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        sites |= visitor.sites
        never |= visitor.never
    return sites, never


def test_local_file_deletes_only_on_allowlist():
    unexpected = _local_deletes()[0] - set(LOCAL_DELETE_ALLOWLIST)
    assert not unexpected, (
        "local file delete outside the allowlist — stored files are removed only per a "
        f"documented lifecycle (#734): {sorted(unexpected)}"
    )


def test_local_delete_allowlist_no_stale_entries():
    stale = set(LOCAL_DELETE_ALLOWLIST) - _local_deletes()[0]
    assert not stale, f"allowlist entries no longer in the code, remove them: {sorted(stale)}"


def test_no_recursive_local_delete_anywhere():
    never = _local_deletes()[1]
    assert not never, sorted(never)


def test_quarantine_purge_helper_is_reached_only_from_purge_due():
    """The file-removing helper is called by name from ``purge_due`` alone,
    only ``run_maintenance`` (the inbound queue sweep) calls that, and no
    other module names either."""
    tree = ast.parse((SRC / "inbound_quarantine.py").read_text(encoding="utf-8"))
    callers: dict[str, set[str]] = defaultdict(set)
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Name) and node.id in {"_purge_item_files", "purge_due"}:
                    callers[node.id].add(fn.name)
    # #856: plus the erasure on request (erase_items_files, called only by
    # patient_erasure: test_erasure_helpers_have_one_caller_each)
    assert callers["_purge_item_files"] == {"purge_due", "erase_items_files"}
    assert callers["purge_due"] == {"run_maintenance"}
    others = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if p.name != "inbound_quarantine.py"
        and re.search(r"\b(_purge_item_files|purge_due)\b", p.read_text(encoding="utf-8"))
    ]
    assert not others, others


def test_synthetic_local_delete_fails_the_lock():
    visitor = _LocalDeletes("synth.py")
    visitor.visit(
        ast.parse(
            "import os, shutil\n"
            "from pathlib import Path\n"
            "def tidy(p):\n"
            "    os.remove(p)\n"
            "    Path(p).unlink()\n"
            "def wipe(p):\n"
            "    shutil.rmtree(p)\n"
            "def harmless(xs):\n"
            "    xs.remove(1)\n"
        )
    )
    assert visitor.sites == {("synth.py", "tidy")}
    assert visitor.never == {("synth.py", "wipe")}
