"""Render the generated MCP docs (#1392) from the live code.

Writes ``docs/mcp-reference.md`` (the user-surface tool reference) and the
Markdown copies of the builder docs page (``docs/builders.md``,
``docs/builders-sk.md``). With ``--check`` it writes nothing and exits 1 when a
committed file differs from what the code renders (CI runs the same check as
``tests/test_1392_mcp_reference.py``).

    uv run python scripts/render_mcp_reference.py          # write
    uv run python scripts/render_mcp_reference.py --check  # verify
"""

from __future__ import annotations

import argparse
import asyncio
import sys


def main(argv: list[str] | None = None) -> int:
    # The reference documents the full user surface: a tool behind a runtime
    # switch (tool_surface.FEATURE_GATED_TOOLS, e.g. the artifact registry) is
    # listed as when its switch is on, so the output never depends on the shell
    # env of whoever runs the script (the tests run with the switches on too).
    import os

    os.environ["ARTIFACT_REGISTRY_ENABLED"] = "true"
    os.environ["HEALTH_FACTS_ENABLED"] = "true"
    os.environ.pop("HEALTH_FACTS_ALLOWED_EMAILS", None)
    from oncofiles import builders_docs, mcp_reference

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail on drift, write nothing")
    args = parser.parse_args(argv)

    outputs = {mcp_reference.REFERENCE_PATH: asyncio.run(mcp_reference.render_live())}
    for lang, path in builders_docs.MD_PATHS.items():
        outputs[path] = builders_docs.markdown(lang)

    stale = []
    for path, text in outputs.items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        stale.append(path)
        if not args.check:
            path.write_text(text, encoding="utf-8")
    rel = [str(p.relative_to(mcp_reference.REPO_ROOT)) for p in stale]
    if args.check:
        if stale:
            print("out of date (run scripts/render_mcp_reference.py): " + ", ".join(rel))
            return 1
        print("up to date")
        return 0
    print("written: " + (", ".join(rel) if rel else "nothing changed"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
