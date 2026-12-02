"""The chat's tool specs stay in step with the MCP tools they call (#1052).

``chat.tools.SPECS`` is the text the local model reads (its wording is part
of the prompt and of the chat scorecard's definition, so it is NOT generated
from the docstrings). This lock checks the part that can silently drift: every
parameter the chat offers exists on the MCP tool function with a compatible
type, a required chat parameter has no default on the tool, a required tool
parameter is offered as required, and the chat never offers ``patient_slug``
or ``ctx`` (the chat scope fixes the patient).
"""

from __future__ import annotations

import inspect
import types
import typing

from oncofiles.chat import tools as chat_tools

KIND_TYPES = {"str": str, "date": str, "int": int, "bool": bool, "list": list}
NEVER_OFFERED = {"ctx", "patient_slug"}


def _base_types(annotation) -> set:
    """The plain types an annotation allows (``str | None`` → {str})."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        out: set = set()
        for arg in typing.get_args(annotation):
            out |= _base_types(arg)
        return out
    if origin is not None:
        return {origin}
    return {annotation}


def _signature(fn):
    hints = typing.get_type_hints(fn)
    return inspect.signature(fn), hints


def test_every_spec_has_a_function():
    assert set(chat_tools.SPECS) == set(chat_tools._functions())


def test_offered_params_exist_with_a_compatible_type():
    for name, spec in chat_tools.SPECS.items():
        sig, hints = _signature(chat_tools._functions()[name])
        for pname, param in spec.params.items():
            assert pname not in NEVER_OFFERED, (name, pname)
            assert pname in sig.parameters, f"{name}: the tool has no parameter {pname!r}"
            allowed = _base_types(hints[pname])
            assert KIND_TYPES[param.kind] in allowed, (name, pname, param.kind, allowed)


def test_required_flags_agree():
    for name, spec in chat_tools.SPECS.items():
        sig, _hints = _signature(chat_tools._functions()[name])
        for pname, param in spec.params.items():
            has_default = sig.parameters[pname].default is not inspect.Parameter.empty
            assert param.required != has_default, (name, pname)
        for pname, p in sig.parameters.items():
            if pname in NEVER_OFFERED or p.default is not inspect.Parameter.empty:
                continue
            assert pname in spec.params and spec.params[pname].required, (name, pname)


def test_list_limits_never_exceed_the_cap():
    for name, spec in chat_tools.SPECS.items():
        for pname, param in spec.params.items():
            if param.maximum is not None:
                assert param.kind == "int", (name, pname)
                assert param.maximum <= chat_tools.MAX_LIST_LIMIT, (name, pname)
