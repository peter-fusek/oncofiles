"""Who may change a fact's review state, and who may write the sidecar's
``fact_review`` journal line (#1073 G3 + G4, follow-up of #1052 option A).

G3: the DB review helpers (``verify_fact`` / ``unverify_fact`` /
``correct_fact``) are called only by the person-facing MCP tools
(``tools/fact_review.py``, which also queue the Drive journal) and by the
journal restore (``database/_fact_review.py``, which never queues). A new
caller would change review state without a journal entry, or queue a Drive
write from a restore.

G4: the journal line is built only inside ``curated/fact_review_journal.py``.
Other modules reach it through ``write`` (the outbox drain), ``carry`` (a
sidecar rewrite keeps the current journal) and the read helpers. Pure AST
scan of ``src/oncofiles``; no data at all.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JOURNAL_MODULE = "curated/fact_review_journal.py"

REVIEW_HELPERS = {"verify_fact", "unverify_fact", "correct_fact"}
# demo_seed.py (#1393): the invented play database marks the /demo patient's
# "checked by a person" values verified; its rows are no curated mirror rows
# (file_id "demo:<n>"), so there is no sidecar and no Drive journal to queue.
REVIEW_CALLERS = {"tools/fact_review.py", "database/_fact_review.py", "demo_seed.py"}

# Journal functions that produce sidecar text, and the modules allowed to use
# them. May only shrink without a maintainer decision.
TEXT_WRITERS = {
    "write": {"tools/curated.py"},
    "carry": {"curated/runner.py", "curated/reocr.py"},
    "with_entries": set(),
    "serialize": set(),
    "_set_line": set(),
    "_strip_line": set(),
    "JOURNAL_KEY": set(),
}


def _modules():
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        yield rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)


def _journal_aliases(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """Names bound to the journal module, and names imported from it."""
    modules: set[str] = set()
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "oncofiles.curated":
                for a in node.names:
                    if a.name == "fact_review_journal":
                        modules.add(a.asname or a.name)
            elif node.module == "oncofiles.curated.fact_review_journal":
                for a in node.names:
                    names[a.asname or a.name] = a.name
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "oncofiles.curated.fact_review_journal":
                    modules.add(a.asname or a.name)
    return modules, names


def test_review_helpers_have_only_the_known_callers():
    found: dict[str, set[str]] = {}
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in REVIEW_HELPERS
            ):
                found.setdefault(rel, set()).add(node.func.attr)
    unexpected = {m: sorted(v) for m, v in found.items() if m not in REVIEW_CALLERS}
    assert not unexpected, (
        "new caller of a fact review helper; it must queue the Drive journal "
        f"like tools/fact_review.py, or be the journal restore: {unexpected}"
    )
    # Both known callers still exist (a rename would silently empty the lock).
    assert set(found) >= REVIEW_CALLERS, sorted(found)


def test_the_restore_never_queues_a_drive_write():
    tree = ast.parse((SRC / "database/_fact_review.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if name:
            assert "enqueue" not in name and "drain" not in name, name
        if isinstance(node, ast.ImportFrom):
            assert node.module != "oncofiles.tools.curated", "restore imports the drain"


def test_only_the_journal_module_builds_the_journal_line():
    used: dict[str, set[str]] = {k: set() for k in TEXT_WRITERS}
    for rel, tree in _modules():
        if rel == JOURNAL_MODULE:
            continue
        mods, names = _journal_aliases(tree)
        for real in names.values():
            if real in TEXT_WRITERS:
                used[real].add(rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in TEXT_WRITERS
                and isinstance(node.value, ast.Name)
                and node.value.id in mods
            ):
                used[node.attr].add(rel)
    unexpected = {k: sorted(v - TEXT_WRITERS[k]) for k, v in used.items() if v - TEXT_WRITERS[k]}
    assert not unexpected, f"journal text writer used outside its allowlist: {unexpected}"
    assert used["write"] == TEXT_WRITERS["write"], used["write"]
    assert used["carry"] == TEXT_WRITERS["carry"], used["carry"]


def test_no_other_module_spells_the_journal_line():
    """No literal or f-string outside the journal module starts a front-matter
    line ``fact_review:<value>``. Log messages (``"fact_review: …"`` as a
    logger argument) are allowed."""
    log_args: set[int] = set()
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel == JOURNAL_MODULE:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"debug", "info", "warning", "error", "exception", "critical"}
            ):
                for arg in node.args[:1]:
                    for sub in ast.walk(arg):
                        log_args.add(id(sub))
        for node in ast.walk(tree):
            if id(node) in log_args:
                continue
            text = None
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            elif isinstance(node, ast.JoinedStr) and node.values:
                first = node.values[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    text = first.value
            if text is None:
                continue
            for line in text.splitlines() or [text]:
                if (
                    line.startswith("fact_review:")
                    and not line.startswith("fact_review: ")
                    or line.startswith("fact_review: [")
                ):
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, offenders
