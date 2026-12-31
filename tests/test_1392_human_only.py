"""#1392: what an agent may never complete (``human_only.HUMAN_ONLY``).

* every dashboard route named in the list exists with that method;
* every operator tool named in it is an operator tool, never a user tool;
* no user tool reaches a function that completes a listed action (AST walk
  from each user tool's function across the package; guarded by a synthetic
  module that does reach one);
* an assistant cannot confirm or correct a record an assistant entered.

Synthetic data only.
"""

from __future__ import annotations

import ast
import inspect
import json

import pytest

from oncofiles import server
from oncofiles.database import Database
from oncofiles.human_only import (
    DASHBOARD,
    HUMAN_APPROVAL_REQUIRED,
    HUMAN_ONLY,
    HUMAN_ONLY_BY_CODE,
    NOT_AVAILABLE,
    ON_REQUEST,
    WHERE_TEXT,
    live_actions,
)
from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS
from oncofiles.tools import clinical_records as cr_tools
from oncofiles.tools import fact_review as fr
from tests.test_no_automatic_deletion import _load_modules, _Module


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


# ── the list itself ───────────────────────────────────────────────────────


def test_the_issue_list_is_covered():
    assert set(HUMAN_ONLY_BY_CODE) == {
        "create_access_token",
        "revoke_access_token",
        "device_import_key",
        "invitation",
        "public_link",
        "drive_connect",
        "drive_disconnect",
        "erasure",
        "confirm_assistant_record",
        "confirm_assistant_rule",
        "cell_change",
    }
    assert len(HUMAN_ONLY_BY_CODE) == len(HUMAN_ONLY)


def test_each_action_says_how_a_person_does_it():
    for a in HUMAN_ONLY:
        assert a.where in WHERE_TEXT, a.code
        assert a.en and a.sk, a.code
        if a.where == DASHBOARD:
            assert a.routes, a.code
        if a.where == ON_REQUEST:
            assert a.operator_tools and not a.routes, a.code
        if a.where == NOT_AVAILABLE:
            assert not a.routes and not a.operator_tools, a.code
    # not built yet (stage 1): on record, never rendered on a public page
    assert not HUMAN_ONLY_BY_CODE["cell_change"].live
    assert "cell_change" not in {a.code for a in live_actions()}


def _custom_routes() -> set[str]:
    tree = ast.parse(inspect.getsource(server))
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "custom_route"
            ):
                path = dec.args[0].value
                methods = next(k.value for k in dec.keywords if k.arg == "methods")
                for m in methods.elts:
                    out.add(f"{m.value} {path}")
    return out


def test_every_listed_route_exists():
    routes = _custom_routes()
    for a in HUMAN_ONLY:
        for route in a.routes:
            assert route in routes, (a.code, route)


def test_listed_mcp_tools_are_operator_only():
    for a in HUMAN_ONLY:
        for tool in a.operator_tools:
            assert tool in OPERATOR_TOOLS, (a.code, tool)
            assert tool not in USER_TOOLS, (a.code, tool)


# ── no user tool reaches a completer ──────────────────────────────────────


def _user_tool_roots() -> list[tuple[str, str]]:
    roots = []
    for key, tool in server.mcp._local_provider._components.items():
        if key.startswith("tool:") and tool.name in USER_TOOLS:
            roots.append((tool.fn.__module__, tool.fn.__name__))
    return roots


def _reached_completers(
    modules: dict[str, _Module], roots: list[tuple[str, str]], completers: set[str]
) -> set[tuple[str, str, str]]:
    """(module, function, completer) for every completer reachable from a root.

    Follows calls by name inside a module, through ``from oncofiles… import``
    names and ``<imported module>.<fn>`` attributes. ``.method`` completers
    match any attribute of that name (``db.method(...)``)."""
    methods = {c[1:] for c in completers if c.startswith(".")}
    qualified = {c for c in completers if not c.startswith(".")}
    todo = list(roots)
    seen: set[tuple[str, str]] = set()
    hits: set[tuple[str, str, str]] = set()
    while todo:
        mod_name, fn_name = todo.pop()
        if (mod_name, fn_name) in seen:
            continue
        seen.add((mod_name, fn_name))
        if f"{mod_name}.{fn_name}" in qualified:
            hits.add((mod_name, fn_name, f"{mod_name}.{fn_name}"))
        mod = modules.get(mod_name)
        if mod is None:
            continue
        if fn_name not in mod.funcs:
            if fn_name in mod.imports:
                todo.append(mod.imports[fn_name])
            continue
        for fn in mod.funcs[fn_name]:
            for node in ast.walk(fn):
                if isinstance(node, ast.Attribute):
                    if node.attr in methods:
                        hits.add((mod_name, fn_name, "." + node.attr))
                    if isinstance(node.value, ast.Name) and node.value.id in mod.imports:
                        src_mod, src_name = mod.imports[node.value.id]
                        target = f"{src_mod}.{src_name}"
                        if target in modules:
                            todo.append((target, node.attr))
                elif isinstance(node, ast.Name):
                    if node.id in mod.funcs:
                        todo.append((mod_name, node.id))
                    elif node.id in mod.imports:
                        todo.append(mod.imports[node.id])
    return hits


def _all_completers() -> set[str]:
    return {c for a in HUMAN_ONLY for c in a.completers}


def test_completers_exist():
    modules = _load_modules()
    db_methods = {n for n in dir(Database) if not n.startswith("__")}
    for c in _all_completers():
        if c.startswith("."):
            assert c[1:] in db_methods, c
        else:
            mod, fn = c.rsplit(".", 1)
            assert fn in modules[mod].funcs, c


def test_user_tool_roots_are_found():
    roots = _user_tool_roots()
    assert len(roots) == len(USER_TOOLS)
    assert ("oncofiles.tools.fact_review", "verify_fact") in roots


def test_no_user_tool_completes_a_human_only_action():
    hits = _reached_completers(_load_modules(), _user_tool_roots(), _all_completers())
    assert hits == set(), sorted(hits)


def test_the_walk_finds_a_planted_completer():
    """Guard the guard: a user tool that reaches a completer through a helper
    in another module (and one calling a Database method) is found."""
    sources = {
        "tools/planted.py": (
            "from oncofiles.planted_helper import share\n"
            "async def planted_tool(ctx):\n"
            "    return await share(ctx)\n"
            "async def planted_db_tool(db):\n"
            "    return await db.create_patient_token('x')\n"
        ),
        "planted_helper.py": (
            "from oncofiles import sharing\n"
            "async def share(ctx):\n"
            "    return await sharing.invite(ctx)\n"
        ),
        "sharing.py": "async def invite(ctx):\n    return None\n",
    }
    modules = _load_modules(sources)
    roots = [
        ("oncofiles.tools.planted", "planted_tool"),
        ("oncofiles.tools.planted", "planted_db_tool"),
    ]
    hits = _reached_completers(modules, roots, _all_completers())
    assert {h[2] for h in hits} == {"oncofiles.sharing.invite", ".create_patient_token"}


# ── an assistant never confirms an assistant's entry ──────────────────────


async def _assistant_fact(db: Database) -> int:
    added = json.loads(
        await cr_tools.add_clinical_record(
            _Ctx(db),
            record_type="lab",
            source="manual",
            param="CEA",
            value_num=4.2,
            unit="ng/mL",
            occurred_at="2027-05-03",
        )  # fmt: skip
    )
    return added["id"]


async def _state(db: Database, record_id: int) -> tuple[str, int]:
    async with db.db.execute(
        "SELECT verification, COUNT(*) OVER () FROM clinical_records "
        "WHERE id = ? AND deleted_at IS NULL",
        (record_id,),
    ) as cur:
        row = await cur.fetchone()
    return row[0], row[1]


async def test_verify_fact_refuses_an_assistant_entry(db: Database):
    fact_id = await _assistant_fact(db)
    answer = json.loads(await fr.verify_fact(_Ctx(db), fact_id))
    assert answer["error"] == HUMAN_APPROVAL_REQUIRED
    assert (await _state(db, fact_id))[0] == "unverified"


async def test_correct_fact_refuses_an_assistant_entry(db: Database):
    fact_id = await _assistant_fact(db)
    answer = json.loads(await fr.correct_fact(_Ctx(db), fact_id, reason="typo", value_num=4.3))
    assert answer["error"] == HUMAN_APPROVAL_REQUIRED
    assert await _state(db, fact_id) == ("unverified", 1)
    async with db.db.execute("SELECT COUNT(*) FROM clinical_records") as cur:
        assert (await cur.fetchone())[0] == 1  # no new version, nothing soft-deleted


async def test_unverify_of_an_assistant_entry_changes_nothing(db: Database):
    fact_id = await _assistant_fact(db)
    answer = json.loads(await fr.unverify_fact(_Ctx(db), fact_id))
    assert answer["status"] == "not_verified"
    assert (await _state(db, fact_id))[0] == "unverified"


@pytest.mark.parametrize("tool", ["verify_fact", "correct_fact"])
def test_both_review_tools_pass_the_human_only_flag(tool):
    src = inspect.getsource(getattr(fr, tool))
    assert "human_only=True" in src


# ── #1618: an assistant confirms only a machine-verified fact ─────────────


async def _rule_fact(db: Database, verification: str) -> int:
    async with db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source, param, value_num, "
        "unit, occurred_at, verification, extracted_by) "
        "VALUES (?, 'lab', 'curated', 'CEA', 4.2, 'ng/mL', '2027-05-03', ?, 'rules-v1')",
        (await _pid(db), verification),
    ) as cur:
        new_id = cur.lastrowid
    await db.db.commit()
    return new_id


async def _pid(db: Database) -> str:
    async with db.db.execute("SELECT patient_id FROM patients ORDER BY rowid LIMIT 1") as cur:
        return (await cur.fetchone())[0]


async def test_verify_fact_refuses_an_unverified_fact(db: Database):
    fact_id = await _rule_fact(db, "unverified")
    answer = json.loads(await fr.verify_fact(_Ctx(db), fact_id))
    assert answer["error"] == HUMAN_APPROVAL_REQUIRED
    assert "machine-verified" in answer["detail"]
    assert (await _state(db, fact_id))[0] == "unverified"


async def test_verify_fact_confirms_a_machine_fact(db: Database):
    fact_id = await _rule_fact(db, "machine")
    answer = json.loads(await fr.verify_fact(_Ctx(db), fact_id))
    assert "error" not in answer
    assert (await _state(db, fact_id))[0] == "verified"
