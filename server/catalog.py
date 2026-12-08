"""The wording the assistant sees: the tool description and `help`, rendered from actions.ACTIONS (the same method as
the CSI MCP's catalog.py). docs/ACTIONS.md is generated from this file (tools/gen_docs.py)."""
from __future__ import annotations

from typing import Any, Literal, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from actions import ACTIONS, GROUP_ORDER, Action
from staad_bridge import __version__

SERVER_VERSION = __version__
SERVER_NAME = "staad"

USAGE_NOTE = (
    "Works with the model open in Bentley STAAD.Pro on this computer (OpenSTAAD). Reads attach to the running "
    "STAAD.Pro by themselves; open_or_save_model and new_model start it when needed. Start with get_model_status; "
    "learn names with list_definitions, get_groups and list_available_results before creating or querying "
    "anything. Build a model: new_model -> define_material -> create_nodes / create_members / generate_frame_grid "
    "/ create_plates -> assign_supports -> assign_member_specs -> define_load_case + add_self_weight + "
    "assign_point_or_member_load / assign_plate_pressure -> define_combination -> check_stability. Analysis type: "
    "set_analysis_type (linear, pdelta, buckling, modal; combinations='repeat_load' for second-order "
    "combinations). STAAD.Pro registers no type library: call_api_read reaches any other Get* method.")
UNITS_NOTE = (
    "UNITS: every action that reads or writes numbers takes params.units (or filters.units for get_results): "
    "kN_m (default), kN_mm, MT_m, kip_ft, kip_in. Inputs are converted to the model's base units around each write "
    "and the user's input units are put back; every answer states its units. Always state the units in answers.")
NO_DESIGN_NOTE = (
    "DESIGN: The assistant never chooses design codes, parameters, sections, loads or limits; they come from the "
    "designer or the model. STAAD.Pro's own design engine does every check during the analysis; this server writes "
    "the commands the STAAD.Pro design dialog writes and reads STAAD.Pro's output (get_design_settings first; the "
    "default code is AISC 360-16; state the code, parameters and units in answers). If something is missing, ask "
    "the user.")
LOCK_NOTE = (
    "LOCKED MODELS: a model with analysis results is locked. Changing it needs allow_unlock: true, which makes the "
    "results out of date (STAAD.Pro deletes or outdates them). Never send allow_unlock: true unless the user agreed "
    "in this conversation; a locked model answers 'confirmation_required' instead. After set_analysis_type or "
    "set_design_settings the results stay unavailable until the next analysis.")
SAFETY_NOTE = (
    "SAFETY AND OUTPUT: every edit action takes dry_run: true (checks everything and reports what it would do; "
    "nothing changes: it stops at the first change and names it, and input-file edits return their full diff) - "
    "use it to show the user the plan before a change they have not seen. Modelling edits, run_analysis and "
    "run_design take snapshot: true (copy of the model file as last saved, first). Every edit that runs is logged "
    "in Documents\\StaadMcp\\change_log.jsonl. A table cut at max_rows is written in full to a CSV in "
    "Documents\\StaadMcp\\exports (csv_file). Edits are not saved until open_or_save_model save or run_analysis.")


#: Short text for the MCP initialize result (clients that show server instructions).
SERVER_INSTRUCTIONS = (
    "One tool, staad(action, params), for Bentley STAAD.Pro on this computer. Start with action='get_model_status'; "
    "action='help' lists the actions and params.topic=<action> gives its parameters. Edits take dry_run, snapshot "
    "and allow_unlock; the design is STAAD.Pro's own (default code AISC 360-16).")


class HelpP(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    topic: str | None = Field(default=None, max_length=80, description=(
        "an action name for its full description and parameters; omitted = the list of actions; 'all' = "
        "everything (large)"))
    topics: list[str] | None = Field(default=None, min_length=1, max_length=10,
                                     description="several action names at once (up to 10), instead of topic")


def _actions(kind: str | None) -> list[Action]:
    acts = [a for a in ACTIONS.values() if kind in (None, a.kind)]
    return sorted(acts, key=lambda a: GROUP_ORDER.index(a.group) if a.group in GROUP_ORDER else 99)


def _literals(annotation: Any) -> list[Any]:
    if get_origin(annotation) is Literal:
        return list(get_args(annotation))
    out: list[Any] = []
    for arg in get_args(annotation):
        out += [v for v in _literals(arg) if v not in out]
    return out


def param_help(a: Action) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, field in a.params.model_fields.items():
        entry: dict[str, Any] = {"required": field.is_required(), "description": field.description or ""}
        if not field.is_required():
            entry["default"] = field.get_default(call_default_factory=True)
        enum = _literals(field.annotation)
        if enum:
            entry["one_of"] = enum
        out[name] = entry
    return out


def brief(a: Action) -> str:
    summary = a.summary
    if len(summary) > 110:
        summary = summary[:107].rsplit(" ", 1)[0] + " ..."
    return f"- {a.name}: {summary}"


def _listing(kind: str) -> list[str]:
    out, group = [], None
    for a in _actions(kind):
        if a.group != group:
            group = a.group
            out.append(f"[{group}]")
        out.append(brief(a))
    return out


def tool_description(mode: str = "all") -> str:
    """Text Claude sees for the MCP tool. mode: 'all', 'read' or 'edit'."""
    out = ["Work with Bentley STAAD.Pro running on this computer (OpenSTAAD). Call with action=<name> and "
           "params={...}. The actions are listed below by name with what they do in a line; their parameters are "
           "NOT listed here. Before the first use of an action, call action='help' with params.topic = its name (or "
           "params.topics = up to 10 names): it returns the full description and every parameter with its "
           "description, default and allowed values.",
           USAGE_NOTE, UNITS_NOTE, NO_DESIGN_NOTE]
    if mode in ("all", "edit"):
        out.append(LOCK_NOTE)
    out.append(SAFETY_NOTE)
    if mode in ("all", "read"):
        out.append("\nREAD ACTIONS (never change or save the model; exports write files only)")
        out.append("- help: params.topic / params.topics = full description and parameters of those actions")
        out += _listing("read")
    if mode in ("all", "edit"):
        out.append("\nEDIT ACTIONS (change the model, its files or STAAD.Pro)")
        out += _listing("edit")
    return "\n".join(out)


def help_index() -> dict[str, Any]:
    return {"version": SERVER_VERSION, "server": SERVER_NAME,
            "readActions": {a.name: a.summary for a in _actions("read")},
            "editActions": {a.name: a.summary for a in _actions("edit")},
            "hint": "params.topic = an action (or params.topics = several) returns its description and parameters "
                    "(description, default, allowed values); topic 'all' = every action at once (large)."}


def help_data(topic: str | None = None) -> dict[str, Any]:
    if topic is None:
        return {"version": SERVER_VERSION, "server": SERVER_NAME, "usage": USAGE_NOTE, "units": UNITS_NOTE,
                "noDesign": NO_DESIGN_NOTE, "safety": SAFETY_NOTE, "locked": LOCK_NOTE,
                "readActions": {a.name: {"summary": a.summary, "params": param_help(a)} for a in _actions("read")},
                "editActions": {a.name: {"summary": a.summary, "params": param_help(a)} for a in _actions("edit")}}
    a = ACTIONS.get(topic)
    if a is None:
        raise ValueError(f"Unknown help topic '{topic}'. Topics: {', '.join(x.name for x in _actions(None))}.")
    return {topic: {"description": a.description, "kind": a.kind, "group": a.group, "params": param_help(a)}}


def help_call(params: dict[str, Any]) -> dict[str, Any]:
    try:
        asked = HelpP.model_validate(params)
        if asked.topics:
            out: dict[str, Any] = {}
            for t in dict.fromkeys(([asked.topic] if asked.topic else []) + asked.topics):
                out.update(help_data(t.strip()))
            return {"status": "ok", **out}
        if asked.topic is None:
            return {"status": "ok", **help_index()}
        return {"status": "ok", **help_data(None if asked.topic == "all" else asked.topic.strip())}
    except (ValueError, ValidationError) as exc:
        return {"status": "error", "error": {"code": "invalid_parameters", "message": str(exc)}}
