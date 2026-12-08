"""Every action Claude can ask STAAD.Pro to do, defined once - the same method as the CSI, Revit and Civil 3D MCP
servers: ONE tool `staad(action, params)`, a strict parameter model per action (unknown parameters are refused),
`help` for the parameters, `dry_run` on every edit, `snapshot` before modelling edits, `allow_unlock` for a model
with results, and one change-log line per edit that ran.

The implementations live in tools_impl.py (one async function per action, parameters as Annotated + Field). This
module builds the parameter models from their signatures, renames the shared safety parameters to the names the
other servers use, adds the actions that are common to all of them (snapshot_model, call_api_read,
get_analysis_log, get_design_settings, run_design, get_groups / set_group) and runs one action at a time.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Awaitable, Callable, Literal, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

import safety
import tools_impl as impl
from tools_impl import UnitPreset, _respond, _staad

ALLOW_UNLOCK_DESCRIPTION = ("true ONLY after the user agreed: the model has analysis results, and this change makes "
                            "them out of date (STAAD.Pro deletes or outdates them); a model with results answers "
                            "'confirmation_required' without it")
DRY_RUN_DESCRIPTION = ("check everything and report what would happen; change nothing (stops at the first change "
                       "and names it; input-file edits return their full diff)")
SNAPSHOT_DESCRIPTION = ("first copy the model file as last saved to _staad_mcp_snapshots next to the model")

#: Parameter names of tools_impl -> names the action takes (same names as the CSI / Revit / Civil 3D servers).
RENAMES = {"confirm_invalidate_results": "allow_unlock"}
#: Parameters the action does not take; the implementation gets this value.
FIXED = {"confirm_overwrite_results": True}


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


@dataclass
class Action:
    name: str
    summary: str
    description: str
    group: str
    kind: Literal["read", "edit"]
    params: type[Params]
    run: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
    long_running: bool = False
    dry_run: bool = False                  # takes dry_run
    snapshot: bool = False                 # takes snapshot
    dry_special: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    renamed: dict[str, str] = field(default_factory=dict)


ACTIONS: dict[str, Action] = {}

GROUP_ORDER = ("Model", "Model reading", "Definitions", "Objects", "Loads", "Geometry", "Input file", "Analysis", "Results",
               "Design", "Output")


def _split_doc(fn: Callable) -> tuple[str, str]:
    doc = inspect.cleandoc(fn.__doc__ or "")
    first = doc.split("\n\n", 1)[0].replace("\n", " ").strip()
    return first, doc


def _model_from(fn: Callable, name: str, dry_run: bool, snapshot: bool) -> tuple[type[Params], dict[str, str]]:
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    renamed: dict[str, str] = {}
    for pname, param in inspect.signature(fn).parameters.items():
        if pname in FIXED:
            continue
        annotation = hints.get(pname, Any)
        default = ... if param.default is inspect.Parameter.empty else param.default
        new = RENAMES.get(pname, pname)
        if new != pname:
            renamed[new] = pname
            annotation = Annotated[bool, Field(description=ALLOW_UNLOCK_DESCRIPTION)]
        fields[new] = (annotation, default)
    if dry_run:
        fields["dry_run"] = (Annotated[bool, Field(description=DRY_RUN_DESCRIPTION)], False)
    if snapshot:
        fields["snapshot"] = (Annotated[bool, Field(description=SNAPSHOT_DESCRIPTION)], False)
    model = create_model(f"{name}_params", __base__=Params, **fields)
    return model, renamed


def register(name: str, fn: Callable[..., Awaitable[dict[str, Any]]], group: str, kind: Literal["read", "edit"],
             long_running: bool = False, snapshot: bool = False, dry_run: bool | None = None,
             summary: str | None = None,
             dry_special: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None) -> None:
    if name in ACTIONS:
        raise ValueError(f"{name} registered twice")
    takes_dry = kind == "edit" if dry_run is None else dry_run
    model, renamed = _model_from(fn, name, takes_dry, snapshot)
    first, doc = _split_doc(fn)
    params = set(inspect.signature(fn).parameters)

    async def run(values: dict[str, Any]) -> dict[str, Any]:
        kwargs = {renamed.get(k, k): v for k, v in values.items() if k not in ("dry_run", "snapshot")}
        kwargs.update({k: v for k, v in FIXED.items() if k in params})
        return await fn(**kwargs)

    ACTIONS[name] = Action(name, summary or first, doc, group, kind, model, run, long_running, takes_dry, snapshot,
                           dry_special, renamed)


# =============================================================================
# Actions shared with the CSI / Revit / Civil 3D servers (new in 0.6.0)
# =============================================================================
async def snapshot_model(
    label: Annotated[str, Field(max_length=40, description="optional text added to the snapshot's file name")] = "",
) -> dict[str, Any]:
    """Copy the model file as last saved to _staad_mcp_snapshots next to the model (time-stamped).

    The newest STAAD_MCP_KEEP_SNAPSHOTS copies (default 20) are kept per model. Unsaved changes in STAAD.Pro are not
    in the copy: save first if they should be.
    """
    return await _respond(lambda: _staad("snapshot_model", label=label))


async def get_analysis_log(
    limit: Annotated[int, Field(ge=1, le=200, description="most messages listed per kind")] = 30,
) -> dict[str, Any]:
    """Diagnostics of the last analysis from STAAD.Pro's output file (.ANL): instabilities by joint and direction,
    warnings, errors (for example a missing licence for an analysis option), the analysis status, when the output was
    written, and whether it is stale (the input was edited after it). Runs nothing."""
    return await _respond(lambda: _staad("analysis_log", limit=limit))


ApiOut = dict[str, Any]


async def call_api_read(
    object: Annotated[Literal["Root", "Geometry", "Property", "Load", "Support", "Output", "Command", "View",
                              "Table"], Field(description="OpenSTAAD object: Root (the application) or a "
                                                          "sub-object")],
    method: Annotated[str, Field(min_length=3, max_length=80, description=(
        "a Get* / Is* / Are* / Count* method of that object, e.g. 'GetNodeCount', 'GetBeamLength'"))],
    args: Annotated[list[int | float | str | bool | ApiOut], Field(max_length=20, description=(
        "the method's arguments in order. Inputs as values; each output as {'out': 'long' | 'double' | 'string' | "
        "'long_array' | 'double_array' | 'string_array', 'size': n for arrays} (OpenSTAAD registers no type "
        "library, so outputs must be declared)"))] = [],      # noqa: B006 - pydantic copies defaults
    max_items: Annotated[int, Field(ge=1, le=5000, description="items shown per output array")] = 200,
) -> dict[str, Any]:
    """Read-only raw OpenSTAAD call: any Get* / Is* / Are* / Count* method no other action covers.

    Nothing in the model changes: only methods with those prefixes are called, never one that writes a file. Values
    come back in OpenSTAAD's base units (get_model_status shows them). A wrong argument count answers
    DISP_E_BADPARAMCOUNT.
    """
    return await _respond(lambda: _staad("call_api_read", group=object, api_method=method, args=list(args),
                                         max_items=max_items))


async def get_design_settings() -> dict[str, Any]:
    """The steel design set-up in the model: the code, the CHECK CODE / SELECT command and its members, the design
    parameters, the units they are in, the codes this server can write (with the yield-stress parameter and the
    parameters each takes) and the default code (AISC 360-16)."""
    async def work() -> dict[str, Any]:
        setup = await _staad("get_analysis_setup")
        return {"steel_design": setup.get("steel_design"), "steel_codes": setup.get("steel_codes"),
                "analysis_commands": setup.get("analysis_commands"), "results_stale": setup.get("results_stale"),
                "model_file": setup.get("model_file"),
                "design_engine": "STAAD.Pro runs the check during the analysis (run_design or run_analysis)"}
    return await _respond(work)


async def run_design(
    ratio_limit: Annotated[float, Field(gt=0, description="review threshold for the summary")] = 0.9,
    save_before_run: Annotated[bool, Field(description="save the model first (default true)")] = True,
) -> dict[str, Any]:
    """Run STAAD.Pro's analysis, which runs the steel design set in the model (set_design_settings), and return the
    design summary: governing member with its ratio, clause and load case, failing members, members over
    ratio_limit, clauses grouped. In STAAD.Pro the design is part of the analysis run."""
    async def work() -> dict[str, Any]:
        # An edit action: with save_before_run the model is saved first, so design commands
        # added in STAAD.Pro and not saved yet are seen; without it nothing is saved here.
        setup = await _staad("get_analysis_setup", save_first=save_before_run)
        if not (setup.get("steel_design") or {}).get("code"):
            from staad_bridge import ValidationError as BridgeValidation
            raise BridgeValidation("The model has no steel design defined.",
                                   hint="Set it with set_design_settings (default code AISC 360-16), then run_design.")
        analysis = await _staad("run_analysis", save_before_run=save_before_run, confirm_overwrite_results=True)
        out: dict[str, Any] = {"analysis": {k: analysis.get(k) for k in ("outcome", "analysis_status",
                                                                         "runtime_seconds")}}
        if analysis.get("outcome") != "completed":
            out["design"] = None
            out["note"] = "The analysis did not complete, so there are no design results."
            return out
        data = await _staad("steel_design_results", units="kN_m", ratio_limit=ratio_limit)
        out["design"] = impl._design_summary(data, ratio_limit)
        out["mismatches"] = data["mismatches"]
        out["api_design_results"] = data.get("api_design_results")
        out["api_mismatches"] = data.get("api_mismatches", [])
        out["output_file"] = data["output_file"]
        return out
    return await _respond(work)


async def get_groups(
    name: Annotated[str | None, Field(description="a group name: list its members; omit to list every group")] = None,
) -> dict[str, Any]:
    """Groups in the model (node, member, plate, solid) with their entities on request."""
    if name:
        return await impl.manage_groups(action="members", name=name)
    return await impl.manage_groups(action="list")


async def set_group(
    name: Annotated[str, Field(min_length=1, description="group name (STAAD.Pro adds a leading '_')")],
    entity_type: Annotated[Literal["node", "member", "plate", "solid"], Field(description="what the group holds")],
    ids: Annotated[list[int | str], Field(min_length=1, description="entity numbers; strings may hold ranges")],
    allow_unlock: Annotated[bool, Field(description=ALLOW_UNLOCK_DESCRIPTION)] = False,
) -> dict[str, Any]:
    """Create a group of nodes, members, plates or solids, read back."""
    return await impl.manage_groups(action="create", name=name, entity_type=entity_type, ids=ids,
                                    confirm_invalidate_results=allow_unlock)


async def _set_units_dry(values: dict[str, Any]) -> dict[str, Any]:
    status = await impl.get_model_status()
    if status.get("status") != "ok":
        return status
    # The same refusals as the call itself (STAADBridge.set_units): units that are already in force change
    # nothing and need nothing; any other preset is refused while an analysis runs and needs allow_unlock on a
    # model with results.
    if (status.get("input_units") or {}).get("preset") != values["unit_preset"]:
        if (status.get("analysis_status") or {}).get("code") == 1:
            return {"status": "error", "dry_run": True, "error": {
                "code": "analysis_running",
                "message": "STAAD.Pro is running an analysis; 'set_units' did not start.",
                "hint": "Poll get_model_status until analysis_status reports completion, then repeat the call."}}
        if status.get("results_available") and not values.get("allow_unlock"):
            return {"status": "confirmation_required", "dry_run": True, "nothing_was_changed": True,
                    "message": "The model has analysis results and 'set_units' modifies it; STAAD.Pro will "
                               "discard or outdate those results.",
                    "how_to_proceed": "Extract any results you still need, then repeat the call with "
                                      "allow_unlock: true.",
                    "details": {"action": "set_units", "results_available": True,
                                "model_file": status.get("model_file")}}
    return {"status": "ok", "dry_run": True, "changed": False, "checks_passed": True,
            "would": {"set_units_to": values["unit_preset"]}, "current_units": status.get("input_units"),
            "results_available": status.get("results_available")}


# =============================================================================
# The catalogue: name, implementation, group, kind
# =============================================================================
_R, _E = "read", "edit"
_TABLE = [
    # name                      implementation                group            kind  options
    ("get_model_status",        impl.get_model_status,        "Model",         _R, {}),
    ("open_or_save_model",      impl.open_or_save_model,      "Model",         _E, {}),
    ("new_model",               impl.new_model,               "Model",         _E, {}),
    ("set_units",               impl.set_units,               "Model",         _E, {"dry_special": _set_units_dry}),
    ("call_api_read",           call_api_read,                "Model",         _R, {}),
    ("list_definitions",        impl.list_definitions,        "Model reading", _R, {}),
    ("get_groups",              get_groups,                   "Model reading", _R, {}),
    ("get_selected",            impl.get_selection,           "Model reading", _R, {}),
    ("inspect_topology",        impl.inspect_topology,        "Model reading", _R, {}),
    ("define_material",         impl.define_material,         "Definitions",   _E, {"snapshot": True}),
    ("define_load_case",        impl.define_load_case,        "Definitions",   _E, {"snapshot": True}),
    ("add_self_weight",         impl.add_self_weight,         "Definitions",   _E, {"snapshot": True}),
    ("define_combination",      impl.define_combination,      "Definitions",   _E, {"snapshot": True}),
    ("define_repeat_load",      impl.define_repeat_load,      "Definitions",   _E, {"snapshot": True}),
    ("create_nodes",            impl.create_nodes,            "Objects",       _E, {"snapshot": True}),
    ("create_members",          impl.create_members,          "Objects",       _E, {"snapshot": True}),
    ("create_beam_element",     impl.create_beam_element,     "Objects",       _E, {"snapshot": True}),
    ("generate_frame_grid",     impl.generate_frame_grid,     "Objects",       _E, {"snapshot": True}),
    ("create_plates",           impl.create_plates,           "Objects",       _E, {"snapshot": True,
                                                                                    "long_running": True}),
    ("assign_supports",         impl.assign_supports,         "Objects",       _E, {"snapshot": True}),
    ("assign_member_specs",     impl.assign_member_specs,     "Objects",       _E, {"snapshot": True}),
    ("assign_plate_thickness",  impl.assign_plate_thickness,  "Objects",       _E, {"snapshot": True}),
    ("set_group",               set_group,                    "Objects",       _E, {"snapshot": True}),
    ("select_objects",          impl.set_selection,           "Objects",       _E, {}),
    ("assign_point_or_member_load", impl.assign_point_or_member_load, "Loads", _E, {"snapshot": True}),
    ("assign_plate_pressure",   impl.assign_plate_pressure,   "Loads",         _E, {"snapshot": True}),
    ("edit_geometry",           impl.edit_geometry,           "Geometry",      _E, {"snapshot": True}),
    ("get_analysis_setup",      impl.get_analysis_setup,      "Analysis",      _R, {}),
    ("get_analysis_log",        get_analysis_log,             "Analysis",      _R, {}),
    ("set_analysis_type",       impl.set_analysis_type,       "Analysis",      _E, {"snapshot": True}),
    ("run_analysis",            impl.run_analysis,            "Analysis",      _E, {"snapshot": True,
                                                                                    "long_running": True}),
    ("check_stability",         impl.check_stability,         "Analysis",      _E, {"snapshot": True,
                                                                                    "long_running": True}),
    ("list_available_results",  impl.list_available_outputs,  "Results",       _R, {}),
    ("get_results",             impl.query_results_table,     "Results",       _R, {}),
    ("get_analysis_summary",    impl.get_analysis_summary,    "Results",       _R, {}),
    ("get_buckling_factors",    impl.get_buckling_factors,    "Results",       _R, {}),
    ("get_design_settings",     get_design_settings,          "Design",        _R, {}),
    ("set_design_settings",     impl.define_steel_design,     "Design",        _E, {"snapshot": True}),
    ("run_design",              run_design,                   "Design",        _E, {"snapshot": True,
                                                                                    "long_running": True}),
    ("get_design_results",      impl.get_steel_design_results, "Design",       _R, {}),
    ("read_input_file",         impl.read_input_file,         "Input file",    _R, {}),
    ("apply_std_commands",      impl.apply_std_commands,      "Input file",    _E, {"snapshot": True}),
    ("set_job_info",            impl.set_job_info,            "Model",         _E, {"snapshot": True}),
    ("capture_view",            impl.capture_view,            "Output",        _R, {}),
    ("export_report",           impl.export_report,           "Output",        _R, {"long_running": True}),
    ("snapshot_model",          snapshot_model,               "Output",        _E, {"dry_run": False}),
]
for _name, _fn, _group, _kind, _opts in _TABLE:
    register(_name, _fn, _group, _kind, **_opts)


# =============================================================================
# Running an action
# =============================================================================
@dataclass
class _Running:
    action: str
    since: float


_lock = asyncio.Lock()
_running: _Running | None = None


def busy_limit(action: str) -> float:
    import os
    act = ACTIONS.get(action)
    name, default = (("STAAD_MCP_BUSY_AFTER_LONG", 1800.0) if act and act.long_running
                     else ("STAAD_MCP_BUSY_AFTER", 120.0))
    try:
        return max(5.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def running() -> _Running | None:
    return _running


def _validation_payload(action: str, exc: ValidationError) -> dict[str, Any]:
    problems = [f"{'.'.join(str(x) for x in e['loc']) or 'params'}: {e['msg']}" for e in exc.errors()]
    return {"status": "error", "error": {"code": "invalid_parameters", "message": f"{action}: " + "; ".join(problems),
                                         "hint": f"action='help', params={{\"topic\": \"{action}\"}} lists the "
                                                 "parameters."}}


def _dry_result(result: dict[str, Any]) -> dict[str, Any]:
    """An implementation's answer under dry_run: the bridge stops at the first change (dry_run_stop)."""
    error = result.get("error") or {}
    if result.get("status") == "error" and error.get("code") == "dry_run_stop":
        details = dict(error.get("details") or {})
        complete = details.pop("complete", False)
        return {"status": "ok", "dry_run": True, "changed": False, "checks_passed": True,
                "message": error.get("message"), "preview": "complete" if complete else "up to the first change",
                **details}
    if result.get("status") == "ok":
        return {**result, "dry_run": True, "changed": False,
                "note": "The dry run reached no change: the call would change nothing."}
    return {**result, "dry_run": True}


async def execute(action: str, params: dict[str, Any] | None,
                  on_start: Callable[[], None] | None = None) -> dict[str, Any]:
    """Validate and run one action (one at a time; see busy_limit). on_start is called when the action starts
    working (after waiting for an earlier one): from then on a client cancellation cannot stop it."""
    global _running
    import catalog
    name = (action or "").strip()
    params = {} if params is None else params
    if not isinstance(params, dict):
        return {"status": "error", "error": {"code": "invalid_parameters", "message": "params must be an object."}}
    if name == "help":
        return catalog.help_call(params)
    act = ACTIONS.get(name)
    if act is None:
        return {"status": "error", "error": {"code": "unknown_action", "message": f"Unknown action '{name}'.",
                                             "hint": "action='help' lists every action."}}
    try:
        validated = act.params.model_validate(params)
    except ValidationError as exc:
        return _validation_payload(name, exc)
    values = validated.model_dump()
    dry = bool(values.get("dry_run"))
    from windows_lock import LockBusy, exclusive
    # A call waits for the one in progress only until that one has used up its time (busy_limit), then answers
    # 'busy'. Without the limit a call queued behind a blocked one (a dialog open in STAAD.Pro) would wait for
    # ever and then run, possibly long after the client and the user had given up on it.
    while True:
        current = _running
        left = None if current is None else busy_limit(current.action) - (time.monotonic() - current.since)
        if left is not None and left <= 0 and _lock.locked():
            seconds = round(time.monotonic() - current.since)
            return {"status": "error", "error": {
                "code": "busy", "message": f"STAAD.Pro has been working on '{current.action}' for {seconds} s, "
                                           "longer than expected. This call did not start.",
                "hint": "If STAAD.Pro shows a dialog or message box, answer it; the waiting call then finishes. "
                        "Otherwise wait and try again."}}
        try:
            # no action named yet (the turn is passing from one call to the next): look again in a second
            await asyncio.wait_for(_lock.acquire(), timeout=1.0 if left is None else max(left, 0.05))
            break
        except asyncio.TimeoutError:
            continue
    try:
        _running = _Running(name, time.monotonic())
        if on_start is not None:
            on_start()
        bridge = impl.get_bridge()
        snap = None
        try:
            with exclusive("model-access"):
                if act.snapshot and values.get("snapshot") and not dry:
                    snap = await impl._respond(lambda: impl._staad("snapshot_model", label=name))
                    if snap.get("status") != "ok":
                        return {**snap, "note": "The snapshot failed, so the edit did not start."}
                if dry and act.dry_special is not None:
                    return await act.dry_special(values)
                # The flag travels with each bridge job (tools_impl._staad): the COM thread sets
                # and clears it itself, so cancelling this task cannot switch a dry run off.
                token = impl.DRY_RUN.set(dry)
                try:
                    result = await act.run(values)
                finally:
                    impl.DRY_RUN.reset(token)
                if dry:
                    return _dry_result(result)
                if snap is not None:
                    result = {**result, "snapshot": {k: snap.get(k) for k in ("snapshot", "model_last_saved",
                                                                              "note")}}
                if act.kind == "edit":
                    # inside the cross-process lock: two clients' servers never interleave log lines or rotate
                    # the log under each other
                    safety.log_change({"action": name,
                                       "model": result.get("model_file") or getattr(bridge, "_model_path", None),
                                       "ok": result.get("status") == "ok", "status": result.get("status"),
                                       "params": values, "outcome": result})
                return result
        except LockBusy as exc:              # another STAAD MCP process holds the model (windows_lock)
            return {"status": "error", "error": {"code": "busy", "message": str(exc)}}
        finally:
            _running = None
    finally:
        _lock.release()
