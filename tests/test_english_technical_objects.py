"""Technical objects are English only (maintainer rule 2026-12-11).

Everything technical is English: identifiers, module and file names, DB
schema, code and reason values, log messages, MCP tool descriptions and
parameter descriptions, comments, docstrings and test names. Slovak is
allowed only in user-facing content (UI copy, locale tables, e-mails to end
users, landing / legal / demo pages, public URL slugs such as ``/onkologia``)
and in DATA the system needs to read Slovak documents (parser keyword lists,
month names, ``fact_codes`` aliases, router keywords, prompt text and worked
examples sent to the local model). Those all live in string literals, which
this lock never reads as identifiers: a route or path string is content, not
a name.

What is checked (stdlib ``ast`` / ``tokenize`` only):

* every identifier in ``src/`` (names, attributes, function / class / argument
  names, keyword arguments) is ASCII and has no part from ``SLOVAK_STEMS``;
  every module / file name in ``src/`` is ASCII and free of them too;
* DDL identifiers in ``migrations/`` (outside comments and string literals);
* no logger call's message literal holds a Slovak diacritic or a Slovak word;
* every MCP tool description, title and parameter description is free of
  Slovak diacritics;
* comments and docstrings in ``src/`` (and ``--`` comments in migrations) hold
  no Slovak sentence. Heuristic per line: after quoted spans (``…``, `…`,
  "…", '…', „…“, «…») and parenthesised glosses are removed, the line still
  has a Slovak diacritic AND a Slovak function word. Quoting a printed Slovak
  form inside an English comment therefore stays fine.

A finding that is genuinely content or data goes into ``ALLOWLIST`` with a
reason. The allowlist may only shrink: ``ALLOWLIST_MAX`` is its size today
and a stale entry fails ``test_allowlist_entries_are_still_needed``.
"""

from __future__ import annotations

import ast
import asyncio
import io
import re
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "oncofiles"
MIGRATIONS = ROOT / "migrations"

DIACRITICS = re.compile(r"[áäčďéěíĺľňóôŕřšťúůýžÁÄČĎÉĚÍĹĽŇÓÔŔŘŠŤÚŮÝŽ]")

# Slovak stems that must not appear in an identifier part (lower case,
# matched at the start of each ``_`` / camelCase part). Proper nouns of
# institutions and agencies (Bory, ÚDZS, NCZI, EZK) are not words and are
# not listed.
SLOVAK_STEMS: tuple[str, ...] = (
    "alebo",
    "datum",
    "davk",
    "dokumenty",
    "hodnot",
    "chyb",
    "ktor",
    "lekar",
    "liecb",
    "meno",
    "nalez",
    "nazov",
    "nemocnic",
    "ockovan",
    "odber",
    "odobran",
    "odosl",
    "onkolog",
    "pacient",
    "poistov",
    "prepust",
    "priecin",
    "priezvisk",
    "rodne",
    "sprav",
    "spracov",
    "subor",
    "vysetren",
    "vysledk",
    "vysledok",
    "zaver",
    "ziadank",
    "zoznam",
)

# Slovak function words (and a few nouns) that mark a sentence. Words that
# are also English (``a``, ``to``, ``do``, ``on``) are left out.
_SLOVAK_WORD_TEXT = """
    ako aby aj ale alebo ani až bol bola bolo boli bude cez dokument dokumenty
    ešte iba ich jej jeho je keď ktorá ktoré ktorého ktorej ktorí ktorý
    lekár len medzi môže musí nie pacient pacienta pacientov počas podľa
    pre pretože pri sa sme som ste sú súbor tento táto tieto toto treba
    už však všetky vo zo záznamy priečinok každý každá
    """
SLOVAK_WORDS: frozenset[str] = frozenset(_SLOVAK_WORD_TEXT.split())

# A word not glued to a hyphen, slash, dot or ``=`` (``pre-store``, ``len=%d``).
_WORD = re.compile(r"(?<![\w\-/.])[^\W\d_]+(?![\w\-/=])")
_QUOTED = re.compile(
    r"``[^`]*``|`[^`]*`|\"[^\"]*\"|“[^”]*”|„[^“”]*[“”]|«[^»]*»"
    r"|(?<!\w)'[^'\n]*'(?!\w)|\([^()]*\)"
)
_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical"})

# (check, "relative/path.py:<token>") -> reason. May only shrink.
ALLOWLIST: dict[tuple[str, str], str] = {}
ALLOWLIST_MAX = 0


def _src_files() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _parts(name: str) -> list[str]:
    return [p.lower() for p in re.split(r"_+|(?<=[a-z0-9])(?=[A-Z])", name) if p]


def _slovak_part(name: str) -> str | None:
    for part in _parts(name):
        for stem in SLOVAK_STEMS:
            if part.startswith(stem):
                return part
    return None


def is_slovak_sentence(line: str) -> bool:
    """A diacritic AND a Slovak function word outside quoted spans."""
    bare = _QUOTED.sub(" ", line)
    if not DIACRITICS.search(bare):
        return False
    return any(w.lower() in SLOVAK_WORDS for w in _WORD.findall(bare))


def _has_slovak_word(text: str) -> bool:
    return any(w.lower() in SLOVAK_WORDS for w in _WORD.findall(text))


def _identifiers(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.lineno, node.name
        elif isinstance(node, ast.arg):
            yield node.lineno, node.arg
        elif isinstance(node, ast.Name):
            yield node.lineno, node.id
        elif isinstance(node, ast.Attribute):
            yield node.lineno, node.attr
        elif isinstance(node, ast.keyword) and node.arg:
            yield node.lineno, node.arg
        elif isinstance(node, ast.alias):
            yield getattr(node, "lineno", 0), node.asname or node.name


def _docstrings(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            const = body[0].value
            for offset, line in enumerate(const.value.splitlines()):
                yield const.lineno + offset, line


def _comments(source: str):
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            yield tok.start[0], tok.string


def _findings() -> dict[tuple[str, str], str]:
    """Every finding of the source checks, keyed like ``ALLOWLIST``."""
    found: dict[tuple[str, str], str] = {}
    for path in _src_files():
        rel = _rel(path)
        if not path.name.isascii() or _slovak_part(path.stem):
            found[("file_name", rel)] = rel
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for lineno, name in _identifiers(tree):
            if not name.isascii() or _slovak_part(name.split(".")[-1]):
                found.setdefault(("identifier", f"{rel}:{name}"), f"{rel}:{lineno}")
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOG_METHODS
                and node.args
            ):
                continue
            base = node.func.value
            base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
            if "log" not in base_name.lower():
                continue
            for sub in ast.walk(node.args[0]):
                if (
                    isinstance(sub, ast.Constant)
                    and isinstance(sub.value, str)
                    and (DIACRITICS.search(sub.value) or _has_slovak_word(sub.value))
                ):
                    found.setdefault(("log", f"{rel}:{node.lineno}"), sub.value[:80])
        for lineno, line in _docstrings(tree):
            if is_slovak_sentence(line):
                found[("docstring", f"{rel}:{lineno}")] = line.strip()[:80]
        for lineno, comment in _comments(source):
            if is_slovak_sentence(comment):
                found[("comment", f"{rel}:{lineno}")] = comment.strip()[:80]
    for path in sorted(MIGRATIONS.glob("*.sql")):
        rel = _rel(path)
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            code, _, comment = line.partition("--")
            if comment and is_slovak_sentence(comment):
                found[("sql_comment", f"{rel}:{lineno}")] = comment.strip()[:80]
            code = re.sub(r"'[^']*'", "", code)
            for word in re.findall(r"[^\W\d][\w]*", code):
                if not word.isascii() or _slovak_part(word):
                    found.setdefault(("sql_identifier", f"{rel}:{word}"), f"{rel}:{lineno}")
    return found


@pytest.fixture(scope="module")
def findings() -> dict[tuple[str, str], str]:
    return _findings()


@pytest.mark.parametrize(
    "check",
    ["file_name", "identifier", "log", "docstring", "comment", "sql_comment", "sql_identifier"],
)
def test_no_slovak_in_technical_objects(findings, check):
    bad = {
        key: where for key, where in findings.items() if key[0] == check and key not in ALLOWLIST
    }
    assert not bad, (
        f"Slovak in {check} (technical objects are English only; Slovak belongs "
        f"in user-facing content or document-reading data, see the module "
        f"docstring): {sorted(bad.items())}"
    )


def test_allowlist_entries_are_still_needed(findings):
    stale = sorted(key for key in ALLOWLIST if key not in findings)
    assert not stale, f"remove stale ALLOWLIST entries: {stale}"


def test_allowlist_only_shrinks():
    assert len(ALLOWLIST) <= ALLOWLIST_MAX, "ALLOWLIST may only shrink"
    assert all(reason.strip() for reason in ALLOWLIST.values())


def test_mcp_tool_texts_have_no_slovak_diacritics():
    from oncofiles.server import mcp

    bad: list[str] = []

    def walk(obj, path: str, tool: str) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if (
                    key in ("description", "title")
                    and isinstance(value, str)
                    and DIACRITICS.search(value)
                ):
                    bad.append(f"{tool} {path}.{key}")
                walk(value, f"{path}.{key}", tool)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, path, tool)

    tools = asyncio.run(mcp.list_tools())
    assert tools
    for tool in tools:
        for label, text in (
            ("description", tool.description),
            ("title", tool.title),
            ("annotations.title", tool.annotations.title if tool.annotations else None),
        ):
            if text and DIACRITICS.search(text):
                bad.append(f"{tool.name} {label}")
        walk(tool.parameters, "parameters", tool.name)
    assert not bad, f"MCP tool texts must be English: {bad}"


# ── the heuristic itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "# Toto je komentár pre pacienta.",
        "Ak súbor chýba, vráti None.",
        "Slovak guide: záznamy z EZK do priečinok, ktorý treba vybrať",
    ],
)
def test_heuristic_flags_slovak_sentences(line):
    assert is_slovak_sentence(line)


@pytest.mark.parametrize(
    "line",
    [
        "# A request (žiadanka) restates an earlier examination.",
        'Lab tables quote "Odobrané: 03.03.2027 07:15" as printed.',
        "``Jana Nováková`` becomes ``JanaNovakova``: letters only.",
        "# S-Glukóza, B-…, P-…",
        "# ÚDZS provider code",
        "Plain English without any diacritic: pre-store copy is made first.",
    ],
)
def test_heuristic_keeps_english_with_quoted_slovak(line):
    assert not is_slovak_sentence(line)


def test_identifier_parts_are_matched_by_stem():
    assert _slovak_part("_BORY_ODBER") == "odber"
    assert _slovak_part("onkologiaPage") == "onkologia"
    assert _slovak_part("oncology_sk_page") is None
    assert _slovak_part("_BORY_SAMPLED") is None
