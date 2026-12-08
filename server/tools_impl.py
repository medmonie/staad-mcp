"""
tools_impl.py
=============

The implementation of every STAAD action: parameters (Annotated + Field, from which
actions.py builds the strict parameter models), the response envelope, and the shaping of
raw result records into bounded tables and engineering summaries (pandas).

* ``staad_bridge.py`` owns everything COM: the connection, the COM worker thread, unit
  handling, return-code checks and the OpenSTAAD calls.
* ``actions.py`` turns these functions into the actions of the single ``staad`` tool
  (names, groups, dry_run / snapshot / allow_unlock, the change log); ``server.py`` serves it.

Every tool returns a dictionary with a ``status`` field:

* ``"ok"``                    - the call succeeded; the payload follows.
* ``"confirmation_required"`` - nothing was changed; the model has analysis
  results (or another model is open) and the caller must confirm explicitly.
* ``"error"``                 - ``error.code`` / ``error.message`` /
  ``error.hint`` explain what happened and what to do next.

Logs go to stderr; nothing here writes to stdout.
"""

import asyncio
import contextvars
import logging
import math
import os
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal


import pandas as pd
from pydantic import Field

from mcp.types import ToolAnnotations

from staad_bridge import (
    RESULT_CATALOGUE,
    SUMMARY_RESULT_TYPES,
    UNIT_PRESETS,
    ConfirmationRequiredError,
    STAADBridge,
    STAADError,
    ValidationError,
    __version__,
    parse_id_list,
    preload_com,
    resolve_preset,
    resolve_result_type,
)

# a level name the logging module does not know must not stop the server at import
_log_level = getattr(logging, os.environ.get("STAAD_MCP_LOG_LEVEL", "INFO").strip().upper(), None)
logging.basicConfig(
    level=_log_level if isinstance(_log_level, int) else logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("staad_mcp.server")

UnitPreset = Literal["kN_m", "kN_mm", "MT_m", "kip_ft", "kip_in"]

# =============================================================================
# Bridge singleton and response envelope
# =============================================================================
_bridge: STAADBridge | None = None


def get_bridge() -> STAADBridge:
    """Create the bridge on first use (keeps import cheap and testable)."""
    global _bridge
    if _bridge is None:
        _bridge = STAADBridge()
    return _bridge


def set_bridge(bridge: STAADBridge | None) -> None:
    """Replace the bridge (used by the offline tests)."""
    global _bridge
    _bridge = bridge


class _Registry:
    """Collects the implementation functions; actions.py turns them into actions."""

    def __init__(self) -> None:
        self.tools: dict[str, tuple[Callable[..., Awaitable[dict[str, Any]]], ToolAnnotations | None]] = {}

    def tool(self, annotations: ToolAnnotations | None = None) -> Callable:
        def register(fn: Callable[..., Awaitable[dict[str, Any]]]) -> Callable:
            self.tools[fn.__name__] = (fn, annotations)
            return fn
        return register


mcp = _Registry()

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
MODIFIES_MODEL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


#: True while the action running in this task is a dry run (set by actions.execute). The value is
#: handed to each bridge job when it is queued, so a job keeps it even if this task is cancelled.
DRY_RUN: contextvars.ContextVar[bool] = contextvars.ContextVar("staad_dry_run", default=False)


async def _staad(method: str, /, **kwargs: Any) -> dict[str, Any]:
    """Run a bridge operation on the COM thread without blocking the event loop."""
    return await asyncio.wrap_future(get_bridge().submit(method, _dry_run=DRY_RUN.get(), **kwargs))


async def _respond(work: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """Execute ``work`` and wrap its outcome in the standard response envelope."""
    try:
        payload = await work()
    except ConfirmationRequiredError as exc:
        return {
            "status": "confirmation_required",
            "nothing_was_changed": True,
            "message": exc.message,
            "how_to_proceed": exc.hint,
            "details": exc.details,
        }
    except STAADError as exc:
        return {"status": "error", "error": exc.to_dict()}
    except Exception as exc:                     # noqa: BLE001 - never leak a traceback to stdio
        log.exception("Unexpected error in tool")
        return {"status": "error",
                "error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}}
    return {"status": "ok", **payload}


# =============================================================================
# Table shaping (pandas)
# =============================================================================
def _sig(value: float, digits: int = 6) -> float:
    """Round to significant digits so small rotations survive and tokens are saved."""
    value = float(value)                         # numpy scalars are not JSON types
    if value == 0 or not math.isfinite(value):
        return 0.0 if value == 0 else value
    return round(value, digits - 1 - int(math.floor(math.log10(abs(value)))))


def _clean(value: Any) -> Any:
    """Convert pandas/numpy scalars to plain JSON-safe Python values."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float):
        return _sig(value)
    return value


def _records(frame: pd.DataFrame, id_columns: list[str]) -> list[dict[str, Any]]:
    out = []
    for row in frame.to_dict("records"):
        clean = {}
        for key, value in row.items():
            value = _clean(value)
            if key in id_columns and isinstance(value, float) and value.is_integer():
                value = int(value)
            clean[key] = value
        out.append(clean)
    return out


def _locate(frame: pd.DataFrame, index: Any, id_columns: list[str], column: str,
            titles: dict[str, str]) -> dict[str, Any]:
    """Describe one extreme value: the value plus the ids that locate it."""
    row = frame.loc[index]
    entry: dict[str, Any] = {"value": _clean(row[column])}
    for key in id_columns:
        if key in frame.columns:
            value = _clean(row[key])
            entry[key] = int(value) if isinstance(value, float) and value.is_integer() else value
    title = titles.get(str(entry.get("load_case")))
    if title:
        entry["load_case_title"] = title
    return entry


def _column_summary(frame: pd.DataFrame, columns: list[str], id_columns: list[str],
                    titles: dict[str, str]) -> dict[str, Any]:
    """Min and max per numeric column with their location; 'governs' names the larger magnitude."""
    summary: dict[str, Any] = {}
    for column in columns:
        series = pd.to_numeric(frame[column], errors="coerce").dropna()
        if series.empty:
            continue
        low, high = series.idxmin(), series.idxmax()
        summary[column] = {
            "min": _locate(frame, low, id_columns, column, titles),
            "max": _locate(frame, high, id_columns, column, titles),
            "governs": "min" if abs(series[low]) > abs(series[high]) else "max",
        }
    return summary


_FILTER_ALIASES: dict[str, str] = {
    "node": "node", "nodes": "node", "node_id": "node", "node_ids": "node", "joint": "node",
    "member": "member", "members": "member", "member_id": "member", "member_ids": "member",
    "beam": "member", "beams": "member", "beam_id": "member", "beam_ids": "member",
    "load_case": "load_case", "load_cases": "load_case", "lc": "load_case",
    "combination": "load_case", "combo": "load_case",
    "end": "end", "frame": "frame", "axes": "frame",
    "component": "component", "min_abs": "min_abs", "sort_by": "sort_by", "order": "order",
    "units": "units", "levels": "levels", "vertical_axis": "vertical_axis",
    "min_nodes_per_level": "min_nodes_per_level", "mode": "mode", "modes": "mode",
    "plate": "plate", "plates": "plate", "plate_id": "plate", "plate_ids": "plate",
    "element": "plate", "elements": "plate",
    "stations": "stations", "distances": "distances", "limit": "limit",
    "deflection_limit": "limit", "quantity": "quantity", "quantities": "quantity",
    "start_node": "start_node", "from_node": "start_node", "end_node": "end_node",
    "to_node": "end_node", "global": "global", "global_axes": "global",
}


def _normalise_filters(filters: dict[str, str] | None, allowed: tuple[str, ...]) -> dict[str, str]:
    """Map filter keys to canonical names and reject keys the result type cannot use."""
    out: dict[str, str] = {}
    for raw_key, raw_value in (filters or {}).items():
        key = _FILTER_ALIASES.get(str(raw_key).strip().lower())
        if key is None or key not in allowed:
            raise ValidationError(
                f"Filter '{raw_key}' is not supported for this result type.",
                hint=f"Supported filters: {', '.join(allowed)}.",
                details={"supported_filters": list(allowed)})
        out[key] = str(raw_value).strip()
    return out


def _number(text: str, name: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ValidationError(f"Filter '{name}' must be a number, got '{text}'.") from None
    if not math.isfinite(value):                 # float() takes 'nan' and 'inf'
        raise ValidationError(f"Filter '{name}' must be a finite number, got '{text}'.")
    return value


def _export_csv(frame: pd.DataFrame, data: dict[str, Any], auto: bool = True) -> str:
    """Write the whole filtered table to Documents\\StaadMcp\\exports; return the file path. Automatic exports (a
    table cut at max_rows) are named ..._auto_<time>.csv and removed after STAAD_MCP_KEEP_EXPORT_DAYS."""
    import safety
    model = data.get("model_file") or ""
    stem = (os.path.splitext(os.path.basename(model))[0] or "model") + "_" + data["result_type"]
    return str(safety.export_frame(frame, stem, "csv", auto=auto))


def _shape_table(data: dict[str, Any], filters: dict[str, str], max_rows: int,
                 export_csv: str = "auto") -> dict[str, Any]:
    """Filter, sort, summarise and truncate raw result records."""
    id_columns: list[str] = data["id_columns"]
    titles: dict[str, str] = data["load_case_titles"]
    frame = pd.DataFrame.from_records(data["records"])
    rows_in_scope = len(frame)
    value_columns = [c for c in data["value_columns"] if c in frame.columns]
    numeric = [c for c in value_columns if pd.api.types.is_numeric_dtype(frame[c])]

    def column(name: str, purpose: str) -> str:
        lookup = {c.lower(): c for c in frame.columns}
        found = lookup.get(name.strip().lower())
        if found is None:
            raise ValidationError(
                f"Column '{name}' ({purpose}) does not exist in this result.",
                details={"columns": list(frame.columns)})
        return found

    component = column(filters["component"], "component") if "component" in filters and \
        rows_in_scope else None
    if "min_abs" in filters and rows_in_scope:
        if component is None:
            raise ValidationError("Filter 'min_abs' needs a 'component' filter, for example "
                                  "{'component': 'FY', 'min_abs': '50'}.")
        threshold = _number(filters["min_abs"], "min_abs")
        frame = frame[pd.to_numeric(frame[component], errors="coerce").abs() >= threshold]

    order = filters.get("order", "").lower()
    if order and order not in ("asc", "desc", "abs_desc"):
        raise ValidationError("Filter 'order' must be 'asc', 'desc' or 'abs_desc'.")
    sort_column = column(filters["sort_by"], "sort_by") if "sort_by" in filters and \
        rows_in_scope else component
    if sort_column is not None and len(frame):
        is_value = sort_column in numeric
        order = order or ("abs_desc" if is_value else "asc")
        if order == "abs_desc" and is_value:
            frame = frame.reindex(frame[sort_column].abs().sort_values(ascending=False).index)
        else:
            frame = frame.sort_values(sort_column, ascending=(order == "asc"), kind="stable")
        sorting = {"column": sort_column, "order": order}
    else:
        sorting = {"column": None, "order": "model order (entity, then load case)"}

    total_rows = len(frame)
    summary = _column_summary(frame, numeric, id_columns, titles) if total_rows else {}
    shown = frame.head(max_rows)
    rows = _records(shown, id_columns)
    truncated = total_rows > len(rows)

    cases_shown = {str(r["load_case"]) for r in rows if "load_case" in r}
    table: dict[str, Any] = {
        "result_type": data["result_type"],
        "derived_by_server": data["derived"],
        "model_file": data["model_file"],
        "units": data["units"],
        "column_units": data["column_units"],
        "columns": [c for c in frame.columns] if total_rows else id_columns + value_columns,
        "rows_in_scope": rows_in_scope,
        "total_rows": total_rows,
        "returned_rows": len(rows),
        "max_rows": max_rows,
        "truncated": truncated,
        "sorted_by": sorting,
        "summary": summary,
        "rows": rows,
        "load_case_titles": {k: v for k, v in titles.items() if k in cases_shown and v},
        "notes": list(data["notes"]),
    }
    if total_rows and (export_csv == "always" or (export_csv == "auto" and truncated)):
        try:
            table["csv_file"] = _export_csv(frame, data, auto=export_csv != "always")
            table["notes"].append(f"All {total_rows} rows were written to csv_file.")
        except OSError as exc:
            table["notes"].append(f"CSV export failed: {exc}")
    if truncated:
        table["notes"].append(
            f"Showing {len(rows)} of {total_rows} rows. The summary covers all {total_rows} rows. "
            "Narrow the scope with load_cases_or_combos / filters, or rank with "
            "filters={'sort_by': '<column>'} to see the governing rows first.")
    if total_rows == 0:
        table["notes"].append("No rows match the requested scope and filters.")
    return table


# =============================================================================
# Engineering summaries
# =============================================================================
def _frame(data: dict[str, Any]) -> pd.DataFrame:
    frame = pd.DataFrame.from_records(data["records"])
    if frame.empty:
        raise ValidationError("The requested scope produced no result rows.")
    return frame


def _with_title(entry: dict[str, Any], titles: dict[str, str]) -> dict[str, Any]:
    title = titles.get(str(entry.get("load_case")))
    if title:
        entry["load_case_title"] = title
    return entry


def _summarise_reactions(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    components = ["FX", "FY", "FZ", "MX", "MY", "MZ"]
    totals = frame.groupby("load_case")[["FX", "FY", "FZ"]].sum()
    totals["resultant"] = (totals[["FX", "FY", "FZ"]] ** 2).sum(axis=1) ** 0.5
    governing_case = totals["resultant"].idxmax()
    per_case = []
    for case, row in totals.sort_values("resultant", ascending=False).head(40).iterrows():
        per_case.append(_with_title({
            "load_case": int(case), "sum_FX": _sig(row["FX"]), "sum_FY": _sig(row["FY"]),
            "sum_FZ": _sig(row["FZ"]), "resultant": _sig(row["resultant"])}, titles))
    return {
        "governing_load_case_by_total_reaction": _with_title({
            "load_case": int(governing_case),
            "total_reaction_resultant": _sig(totals.loc[governing_case, "resultant"])}, titles),
        "peak_reactions": {c: _locate(frame, frame[c].abs().idxmax(), ["node", "load_case"], c,
                                      titles) for c in components},
        "totals_per_load_case": per_case,
        "totals_truncated": len(totals) > len(per_case),
        "scope": {"supports": int(frame["node"].nunique()),
                  "load_cases": int(frame["load_case"].nunique()), "rows_scanned": len(frame)},
    }


def _summarise_displacements(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    components = ["DX", "DY", "DZ", "RX", "RY", "RZ", "RES"]
    worst = frame.loc[frame.groupby("load_case")["RES"].idxmax()].sort_values(
        "RES", ascending=False)
    per_case = [_with_title({"load_case": int(r["load_case"]), "node": int(r["node"]),
                             "max_resultant": _sig(r["RES"])}, titles)
                for _, r in worst.head(40).iterrows()]
    return {
        "governing": _locate(frame, frame["RES"].idxmax(), ["node", "load_case"], "RES", titles),
        "peak_displacements": {c: _locate(frame, frame[c].abs().idxmax(), ["node", "load_case"],
                                          c, titles) for c in components},
        "max_resultant_per_load_case": per_case,
        "per_load_case_truncated": len(worst) > len(per_case),
        "scope": {"nodes": int(frame["node"].nunique()),
                  "load_cases": int(frame["load_case"].nunique()), "rows_scanned": len(frame)},
    }


def _summarise_modes(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame = _frame(data).sort_values("mode")
    first = frame.iloc[0]
    summary: dict[str, Any] = {
        "modes_extracted": int(len(frame)),
        "fundamental_mode": {"mode": int(first["mode"]), "frequency_hz": _sig(first["frequency_hz"]),
                             "period_s": _clean(first["period_s"])},
    }
    if "participation_x_pct" in frame.columns:
        dominant, cumulative, modes_for_90 = {}, {}, {}
        for axis in ("x", "y", "z"):
            part, cum = f"participation_{axis}_pct", f"cumulative_{axis}_pct"
            top = frame.loc[frame[part].idxmax()]
            dominant[axis.upper()] = {"mode": int(top["mode"]), "period_s": _clean(top["period_s"]),
                                      "frequency_hz": _sig(top["frequency_hz"]),
                                      "participation_pct": _sig(top[part])}
            cumulative[axis.upper()] = _sig(frame[cum].iloc[-1])
            reached = frame[frame[cum] >= 90.0]
            modes_for_90[axis.upper()] = int(reached["mode"].iloc[0]) if len(reached) else None
        summary.update({
            "dominant_mode_per_direction": dominant,
            "cumulative_mass_participation_pct": cumulative,
            "modes_needed_for_90_pct": modes_for_90,
        })
    else:
        summary["note"] = "This STAAD.Pro version does not expose modal mass participation."
    summary["modes"] = _records(frame.head(30), ["mode"])
    summary["modes_truncated"] = len(frame) > 30
    return summary


def _summarise_drifts(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    ratio_columns = [c for c in frame.columns if c.startswith("drift_ratio_")]
    governing, envelope = {}, []
    for column in ratio_columns:
        direction = column.rsplit("_", 1)[-1]
        series = pd.to_numeric(frame[column], errors="coerce")
        if series.dropna().empty:
            continue
        row = frame.loc[series.idxmax()]
        ratio = float(row[column])
        governing[direction] = _with_title({
            "drift_ratio": _sig(ratio),
            "as_fraction": f"1/{round(1 / ratio):d}" if ratio > 0 else "0",
            "drift": _sig(float(row[f"drift_{direction}"])),
            "level": int(row["level"]), "elevation": _sig(float(row["elevation"])),
            "storey_height": _sig(float(row["storey_height"])),
            "load_case": int(row["load_case"])}, titles)
    for level, group in frame.groupby("level"):
        entry: dict[str, Any] = {"level": int(level),
                                 "elevation": _sig(float(group["elevation"].iloc[0])),
                                 "storey_height": _sig(float(group["storey_height"].iloc[0]))}
        for column in ratio_columns:
            direction = column.rsplit("_", 1)[-1]
            series = pd.to_numeric(group[column], errors="coerce")
            if series.dropna().empty:
                continue
            row = group.loc[series.idxmax()]
            entry[f"max_drift_ratio_{direction}"] = _sig(float(row[column]))
            entry[f"governing_load_case_{direction}"] = int(row["load_case"])
        envelope.append(entry)
    return {
        "governing_drift": governing,
        "envelope_per_level": envelope[:60],
        "envelope_truncated": len(envelope) > 60,
        "scope": {"storeys": int(frame["level"].nunique()),
                  "load_cases": int(frame["load_case"].nunique()), "rows_scanned": len(frame)},
    }


def _peak(frame: pd.DataFrame, column: str, ids: list[str], titles: dict[str, str]
          ) -> dict[str, Any] | None:
    series = pd.to_numeric(frame[column], errors="coerce").abs().dropna()
    if series.empty:
        return None
    return _locate(frame, series.idxmax(), ids, column, titles)


def _summarise_envelope(data: dict[str, Any], top_n: int = 10, **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    out: dict[str, Any] = {"enveloped_load_cases": sorted(int(c) for c in
                                                         frame["load_case"].unique())}
    for quantity, group in frame.groupby("quantity"):
        g = group.reset_index(drop=True)
        governing = g.loc[g["abs_max"].idxmax()]
        per_member = g.loc[g.groupby("member")["abs_max"].idxmax()].sort_values(
            "abs_max", ascending=False)
        out[str(quantity)] = {
            "governing": _with_title({
                "member": int(governing["member"]), "load_case": int(governing["load_case"]),
                "abs_max": _sig(governing["abs_max"]),
                "at": _sig(governing["max_at"] if abs(governing["max"]) >= abs(governing["min"])
                           else governing["min_at"])}, titles),
            "critical_members": [_with_title({
                "member": int(r["member"]), "load_case": int(r["load_case"]),
                "abs_max": _sig(r["abs_max"]), "min": _sig(r["min"]), "max": _sig(r["max"])},
                titles) for _, r in per_member.head(top_n).iterrows()]}
    out["scope"] = {"members": int(frame["member"].nunique()), "rows_scanned": len(frame)}
    return out


def _summarise_deflections(data: dict[str, Any], limit: float | None = None, top_n: int = 10,
                           **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    worst = frame.loc[frame["max_local"].abs().idxmax()]
    # a member that does not deflect has no span ratio: None in the record, NaN in the frame (and NaN is true)
    ratio = worst["span_ratio"]
    out: dict[str, Any] = {"governing": _with_title({
        "member": int(worst["member"]), "load_case": int(worst["load_case"]),
        "max_local": _sig(worst["max_local"]), "span_ratio": _clean(ratio),
        "as_fraction": f"L/{round(ratio)}" if pd.notna(ratio) and ratio else None},
        titles)}
    per_member = frame.loc[frame.groupby("member")["max_local"].apply(
        lambda s: s.abs().idxmax())].sort_values("max_local", key=abs, ascending=False)
    out["largest"] = [_with_title({"member": int(r["member"]), "load_case": int(r["load_case"]),
                                   "max_local": _sig(r["max_local"]),
                                   "span_ratio": _clean(r["span_ratio"])}, titles)
                      for _, r in per_member.head(top_n).iterrows()]
    if limit and "passes" in frame.columns:
        failing = per_member[per_member["passes"] == False]   # noqa: E712
        out["limit"] = f"L/{limit:g}"
        out["members_over_limit"] = [int(m) for m in failing["member"].head(200)]
        out["count_over_limit"] = int(len(failing))
    out["scope"] = {"members": int(frame["member"].nunique()), "rows_scanned": len(frame)}
    return out


def _summarise_along(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    ids = ["member", "load_case", "distance"]
    return {"peaks": {c: _peak(frame, c, ids, titles) for c in ("FX", "FY", "FZ", "MX", "MY", "MZ")},
            "scope": {"members": int(frame["member"].nunique()), "rows_scanned": len(frame)}}


def _summarise_plate_forces(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    ids = ["plate", "load_case"]
    # the columns plate_forces has (staad_bridge.RESULT_CATALOGUE): moments, shears and membrane forces per width
    columns = [c for c in ("MX", "MY", "MXY", "QX", "QY", "NX", "NY", "NXY") if c in frame.columns]
    return {"peaks": {c: _peak(frame, c, ids, titles) for c in columns},
            "scope": {"plates": int(frame["plate"].nunique()), "rows_scanned": len(frame)}}


def _summarise_plate_stresses(data: dict[str, Any], limit: float | None = None, top_n: int = 10,
                              **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    ids = ["plate", "load_case"]
    per_plate = frame.loc[frame.groupby("plate")["VM_max"].idxmax()].sort_values(
        "VM_max", ascending=False)
    out: dict[str, Any] = {
        "peak_von_mises": _peak(frame, "VM_max", ids, titles),
        "peak_principal": {c: _peak(frame, c, ids, titles)
                           for c in ("SMAX_top", "SMIN_top", "SMAX_bottom", "SMIN_bottom")},
        "highest_plates": [_with_title({"plate": int(r["plate"]), "load_case": int(r["load_case"]),
                                        "VM_max": _sig(r["VM_max"])}, titles)
                           for _, r in per_plate.head(top_n).iterrows()]}
    if limit:
        over = per_plate[per_plate["VM_max"] > limit]
        out["stress_limit"] = limit
        out["count_over_limit"] = int(len(over))
        out["plates_over_limit"] = [int(p) for p in over["plate"].head(200)]
    out["scope"] = {"plates": int(frame["plate"].nunique()), "rows_scanned": len(frame)}
    return out


def _summarise_static_check(data: dict[str, Any], limit: float | None = None, **_: Any
                            ) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    worst = frame.loc[frame["residual_pct"].idxmax()]
    tolerance = limit if limit else 0.1
    out_of_balance = frame[frame["residual_pct"] > tolerance]
    return {"worst_case": _with_title({"load_case": int(worst["load_case"]),
                                       "residual_pct": _sig(worst["residual_pct"])}, titles),
            "tolerance_pct": tolerance,
            "cases_out_of_balance": [int(c) for c in out_of_balance["load_case"]],
            "all_in_balance": bool(out_of_balance.empty),
            "scope": {"load_cases": int(frame["load_case"].nunique())}}


def _summarise_plate_corners(data: dict[str, Any], **_: Any) -> dict[str, Any]:
    frame, titles = _frame(data), data["load_case_titles"]
    ids = ["plate", "node", "load_case"]
    columns = [c for c in ("FX", "FY", "FZ", "MX", "MY", "MZ") if c in frame.columns]
    return {"peaks": {c: _peak(frame, c, ids, titles) for c in columns},
            "scope": {"plates": int(frame["plate"].nunique()), "rows_scanned": len(frame)}}


_SUMMARISERS: dict[str, Callable[..., dict[str, Any]]] = {
    "static_check": _summarise_static_check,
    "plate_corner_forces": _summarise_plate_corners,
    "support_reactions": _summarise_reactions,
    "node_displacements": _summarise_displacements,
    "modal_frequencies": _summarise_modes,
    "story_drifts": _summarise_drifts,
    "member_force_envelope": _summarise_envelope,
    "member_deflections": _summarise_deflections,
    "member_forces_along_length": _summarise_along,
    "plate_forces": _summarise_plate_forces,
    "plate_stresses": _summarise_plate_stresses,
}


# =============================================================================
# MCP tools
# =============================================================================
@mcp.tool(annotations=READ_ONLY)
async def get_model_status() -> dict[str, Any]:
    """Connect to the active STAAD.Pro model and report its state.

    Returns the STAAD.Pro version, the active .std file path, the current
    input units and base unit system, whether analysis results are available
    (with the analysis status code, warnings and errors) and model counts:
    nodes, members, plates, solids, primary load cases, load combinations and
    supports. Call this first in every session. If STAAD.Pro is not running or
    no model is open, the error explains how to fix it.
    """
    return await _respond(lambda: _staad("get_model_status"))


@mcp.tool(annotations=MODIFIES_MODEL)
async def open_or_save_model(
    action: Annotated[Literal["open", "save"], Field(
        description="'open' a .std file (launching STAAD.Pro if needed) or 'save' the active model.")],
    file_path: Annotated[str | None, Field(
        description="Full path of the .std file. Required for 'open'. For 'save' it is optional: "
                    "when given and different from the active model, the model is saved and a "
                    "copy is written to this path (STAAD.Pro stays on the original file).")] = None,
    if_model_open: Annotated[Literal["refuse", "save_then_switch", "switch_without_saving"], Field(
        description="Only for 'open' when a different model is already open. 'refuse' (default) "
                    "changes nothing and asks for confirmation.")] = "refuse",
    launch_if_not_running: Annotated[bool, Field(
        description="For 'open': start STAAD.Pro when no instance is running.")] = True,
) -> dict[str, Any]:
    """Open a .std model file or save the active model.

    open: attaches to the running STAAD.Pro (or launches it), opens the file
    and returns the same report as get_model_status. If another model is open
    the call returns status "confirmation_required" unless if_model_open says
    what to do with it.

    save: saves the active model silently and reports whether the file on disk
    was rewritten. An existing file is never overwritten by the optional copy.
    """
    async def work() -> dict[str, Any]:
        if action == "open":
            if not file_path:
                raise ValidationError("file_path is required when action is 'open'.")
            return await _staad("open_model", file_path=file_path, if_model_open=if_model_open,
                                launch_if_not_running=launch_if_not_running)
        return await _staad("save_model", file_path=file_path)

    return await _respond(work)


@mcp.tool(annotations=MODIFIES_MODEL)
async def set_units(
    unit_preset: Annotated[UnitPreset, Field(
        description="Working units: kN_m, kN_mm, MT_m (metric ton, metre), kip_ft or kip_in.")],
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Set STAAD.Pro's active working (input) units and confirm the resulting state.

    The change is verified by reading the units back from STAAD.Pro. The
    response reports the input units now in force and the model's base unit
    system. Result queries report in the working units set here unless a call
    names another preset. If the model has analysis results the call returns
    status "confirmation_required" unless allow_unlock is true.
    """
    return await _respond(lambda: _staad(
        "set_units", unit_preset=unit_preset,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=READ_ONLY)
async def list_definitions(
    max_items: Annotated[int, Field(
        ge=1, le=500, description="Maximum entries returned per category.")] = 100,
) -> dict[str, Any]:
    """List what is defined in the active model.

    Returns materials (with E, Poisson's ratio, G, density in base units),
    section properties (reference number, name, steel table, members
    assigned), primary load cases, load combinations (with their factored
    terms) and supports grouped by type and releases. Each category reports
    its total count and whether the list was truncated at max_items.
    """
    return await _respond(lambda: _staad("list_definitions", max_items=max_items))


@mcp.tool(annotations=MODIFIES_MODEL)
async def create_beam_element(
    start_xyz: Annotated[list[float], Field(
        min_length=3, max_length=3, description="Start point [x, y, z] in the `units` preset.")],
    end_xyz: Annotated[list[float], Field(
        min_length=3, max_length=3, description="End point [x, y, z] in the `units` preset.")],
    section_name: Annotated[str, Field(
        min_length=1,
        description="Name of a section already in the model (see list_definitions); or a steel "
                    "table section as 'Table:Name', e.g. 'European:IPE300'; or a prismatic "
                    "shorthand 'RECT <depth>x<width>' / 'CIRC <diameter>' in the `units` length.")],
    material_name: Annotated[str | None, Field(
        description="Material defined in the model, e.g. 'STEEL' or 'CONCRETE'. Optional.")] = None,
    units: Annotated[UnitPreset, Field(
        description="Units of the coordinates and section dimensions.")] = "kN_m",
    section_table: Annotated[str | None, Field(
        description="Steel table when section_name is not yet in the model: American, "
                    "Australian, British, Canadian, Chinese, Dutch, European, French, German, "
                    "Indian, Japanese, Russian, SouthAfrican, Spanish, Venezuelan, Korean, "
                    "Aluminum, USColdformed, ISColdformed.")] = None,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Create one beam/member between two points and assign its section (and material).

    Existing nodes within 1 mm of an end point are reused; otherwise the node
    is created. The section and material are validated before any geometry is
    touched, and every step is verified by reading the model back (node
    coordinates, member incidence, assigned section and material). Returns the
    new member number and both node numbers, flagged as created or reused.

    If the model has analysis results the call changes nothing and returns
    status "confirmation_required"; repeat with allow_unlock: true
    after the user agrees. The model is not saved by this tool.
    """
    return await _respond(lambda: _staad(
        "create_beam_element", start_xyz=start_xyz, end_xyz=end_xyz, section_name=section_name,
        material_name=material_name, units=units, section_table=section_table,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def assign_point_or_member_load(
    target_type: Annotated[Literal["node", "member"], Field(
        description="'node' for nodal loads, 'member' for member loads.")],
    object_ids: Annotated[list[int | str], Field(
        min_length=1, description="Node or member numbers. Strings may hold ranges: '1-5', "
                                  "'10 TO 20'.")],
    load_case: Annotated[str, Field(
        min_length=1, description="Primary load case number or title.")],
    values: Annotated[list[float], Field(
        min_length=1, max_length=6,
        description="node: [P] along `direction`, or [FX, FY, FZ, MX, MY, MZ]. "
                    "member concentrated: [P, d1] or [P, d1, d2]. "
                    "member uniform: [w] full length, or [w, d1, d2] or [w, d1, d2, d3]. "
                    "member distributed (trapezoidal): [w1, w2] full length or [w1, w2, d1, d2]. "
                    "d1/d2 are distances from the member start; the last distance is a "
                    "perpendicular offset.")],
    direction: Annotated[str, Field(
        description="node: GX, GY, GZ (force) or MX, MY, MZ (moment), used with a single value. "
                    "member: X, Y, Z (local), GX, GY, GZ (global), PX, PY, PZ (projected).")] = "GY",
    load_type: Annotated[str, Field(
        description="'concentrated' (point force), 'concentrated_moment', 'uniform', "
                    "'uniform_moment' or 'distributed' (trapezoidal). Nodes accept "
                    "'concentrated' only.")] = "concentrated",
    units: Annotated[UnitPreset, Field(
        description="Units of the values: force, force/length, moment and distances.")] = "kN_m",
    create_load_case_if_missing: Annotated[bool, Field(
        description="Create a new primary load case when `load_case` is a title that does not "
                    "exist.")] = False,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Assign nodal forces/moments or member point, uniform or trapezoidal loads.

    The loads go into one primary load case (combinations hold no loads of
    their own). Signs follow STAAD.Pro: a downward gravity load in global Y
    is negative with direction GY. Every OpenSTAAD return code is checked and
    the load count on each node/member is read back before and after.

    If the model has analysis results the call changes nothing and returns
    status "confirmation_required". The model is not saved by this tool.
    """
    return await _respond(lambda: _staad(
        "assign_load", target_type=target_type, object_ids=object_ids, load_case=load_case,
        values=values, direction=direction, load_type=load_type, units=units,
        create_load_case_if_missing=create_load_case_if_missing,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def run_analysis(
    save_before_run: Annotated[bool, Field(
        description="Save the .std file first. The analysis engine reads the file on disk, so "
                    "unsaved edits are not analysed when this is false.")] = True,
    confirm_overwrite_results: Annotated[bool, Field(
        description="Set true to re-run when results already exist (they are replaced).")] = False,
    wait_for_completion: Annotated[bool, Field(
        description="Wait for the analysis to finish. Set false for long runs and poll "
                    "get_model_status.")] = True,
    add_perform_analysis_if_missing: Annotated[bool, Field(
        description="Add a PERFORM ANALYSIS command (and save) when the model has none.")] = False,
) -> dict[str, Any]:
    """Run the STAAD.Pro analysis on the active model and report the outcome.

    Saves first (optional), runs the analysis silently, then reads the
    analysis status: outcome (completed, failed, started, still_running),
    warning and error counts with the first messages, whether results are now
    available, and the runtime in seconds. Results from an earlier run are
    replaced by the new ones.
    """
    return await _respond(lambda: _staad(
        "run_analysis", save_before_run=save_before_run,
        confirm_overwrite_results=confirm_overwrite_results,
        wait_for_completion=wait_for_completion,
        add_perform_analysis_if_missing=add_perform_analysis_if_missing))


def _options(chosen: dict[str, str]) -> dict[str, Any]:
    """Turn normalised string filters into collect_results options."""
    options: dict[str, Any] = {}
    if "load_case" in chosen:
        options["restrict_cases"] = [t for t in chosen["load_case"].replace(";", ",").split(",")
                                     if t.strip()]
    for key in ("frame", "end", "vertical_axis"):
        if key in chosen:
            options[key] = chosen[key]
    if "levels" in chosen:
        options["levels"] = [_number(t, "levels")
                             for t in chosen["levels"].replace(";", ",").split(",") if t.strip()]
    if "distances" in chosen:
        options["distances"] = [_number(t, "distances")
                                for t in chosen["distances"].replace(";", ",").split(",")
                                if t.strip()]
    for key in ("min_nodes_per_level", "stations"):
        if key in chosen:
            options[key] = int(_number(chosen[key], key))
    if "limit" in chosen:
        options["limit"] = _number(chosen["limit"], "limit")
    if "quantity" in chosen:
        wanted = [t.strip().upper() for t in chosen["quantity"].replace(";", ",").split(",")
                  if t.strip()]
        bad = [q for q in wanted if q not in ("MZ", "MY", "FY", "FZ", "FX")]
        if bad:
            raise ValidationError(f"quantity must be MZ, MY, FY, FZ or FX (got {bad}).")
        options["quantities"] = wanted
    if "mode" in chosen:
        options["modes"] = parse_id_list(chosen["mode"], "mode")
    for key in ("start_node", "end_node"):
        if key in chosen:
            ids = parse_id_list(chosen[key], key)
            if len(ids) != 1:
                raise ValidationError(f"{key} must be one node number.")
            options[key] = ids[0]
    if "global" in chosen:
        flag = chosen["global"].strip().lower()
        if flag not in ("yes", "no", "true", "false", "1", "0"):
            raise ValidationError("global must be yes or no.")
        options["global"] = flag in ("yes", "true", "1")
    return options


def _scope(chosen: dict[str, str]) -> dict[str, Any]:
    return {"node_ids": parse_id_list(chosen.get("node"), "node") or None,
            "member_ids": parse_id_list(chosen.get("member"), "member") or None,
            "plate_ids": parse_id_list(chosen.get("plate"), "plate") or None}


@mcp.tool(annotations=READ_ONLY)
async def query_results_table(
    result_type: Annotated[str, Field(
        description="node_displacements, support_reactions, member_end_forces, "
                    "member_forces_along_length, member_force_envelope, member_deflections, "
                    "member_displacements, plate_forces, plate_corner_forces, "
                    "plate_line_resultants, plate_stresses, static_check, modal_frequencies, "
                    "mode_shapes, story_drifts or load_listing. See list_available_results.")],
    load_cases_or_combos: Annotated[list[str] | None, Field(
        description="Load case / combination numbers or titles. Omit for all cases.")] = None,
    filters: Annotated[dict[str, str] | None, Field(
        description="Optional filters, all values as strings. Scope: 'node' / 'member' / 'plate' "
                    "('12', '1,2,5-10', '1 TO 20'), 'load_case', 'end' (start|end), 'mode', "
                    "'quantity' (MZ,MY,FY,FZ,FX). Options: 'stations' (number of points along a "
                    "member), 'distances' ('0,1.5,3'), 'limit' (deflection L/limit, e.g. '360'), "
                    "'frame' (local|global), 'units' (preset), 'levels' and 'vertical_axis' "
                    "(story drifts), 'start_node' / 'end_node' for plate_line_resultants "
                    "(with 'plate' = the plates on one side of the line). Ranking: 'component' with 'min_abs', 'sort_by' with 'order' "
                    "(asc|desc|abs_desc).")] = None,
    max_rows: Annotated[int, Field(
        ge=1, le=500, description="Maximum rows returned; the summary always covers all rows.")] = 50,
    export_csv: Annotated[Literal["auto", "always", "never"], Field(
        description="Write the whole filtered table to a CSV file in Documents\\StaadMcp\\exports "
                    "(csv_file in the answer): 'auto' when the table is cut at max_rows.")] = "auto",
) -> dict[str, Any]:
    """Query analysis results as a bounded table of structured records.

    Reads the requested result type for the given load cases/combinations,
    applies the filters, and returns at most max_rows rows together with
    summary metadata: rows in scope, total rows after filtering, whether the
    table was truncated, and for every numeric column the minimum and maximum
    with the node/member/plate and load case where they occur ('governs' names
    the one with the larger magnitude). The summary always covers all rows, so
    governing values are never lost to truncation; a truncated table is also
    written to CSV (export_csv).

    Values are converted from STAAD.Pro's base units to the model's working
    units (or filters['units']) and the response states the unit of each
    column. Rotations are in radians.
    """
    async def work() -> dict[str, Any]:
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
            raise ValidationError("max_rows must be a positive whole number.")   # a caller inside the server
        spec = resolve_result_type(result_type)
        chosen = _normalise_filters(filters, spec.filters)
        data = await _staad(
            "collect_results", result_type=spec.name, load_cases=load_cases_or_combos,
            options=_options(chosen), units=chosen.get("units"), **_scope(chosen))
        return _shape_table(data, chosen, max_rows, export_csv)

    return await _respond(work)


_SUMMARY_TYPES = SUMMARY_RESULT_TYPES      # one list: list_available_results reports it as summary_tool


@mcp.tool(annotations=READ_ONLY)
async def get_analysis_summary(
    result_type: Annotated[
        Literal["support_reactions", "story_drifts", "modal_frequencies", "node_displacements",
                "member_force_envelope", "member_deflections", "member_forces_along_length",
                "plate_forces", "plate_stresses", "plate_corner_forces", "static_check"],
        Field(description="Result category to summarise.")],
    load_cases: Annotated[list[str] | None, Field(
        description="Load case / combination numbers or titles: the set the envelope runs over. "
                    "Omit for all cases. Ignored for modal_frequencies.")] = None,
    units: Annotated[UnitPreset | None, Field(
        description="Units for the summary. Defaults to the model's working units.")] = None,
    limit: Annotated[float | None, Field(
        gt=0, description="member_deflections: the L/limit criterion (e.g. 360). plate_stresses: "
                          "a von Mises stress limit in `units`. static_check: the residual "
                          "tolerance in per cent (default 0.1). Lists what exceeds it.")] = None,
    top_n: Annotated[int, Field(ge=1, le=100, description="How many critical items to list.")] = 10,
    filters: Annotated[dict[str, str] | None, Field(
        description="Optional scope: 'member', 'plate', 'node' id lists.")] = None,
) -> dict[str, Any]:
    """Return a concise, engineering-ready summary of one result category.

    support_reactions: governing case by total reaction, peak per component,
    totals per case. node_displacements: governing resultant and peaks.
    modal_frequencies: fundamental period, dominant modes, cumulative mass
    participation. story_drifts: governing drift ratio per direction and the
    envelope per level (server-derived, elastic, unamplified).
    member_force_envelope: critical members by moment, shear and axial force,
    enveloped over the chosen load cases. member_deflections: governing member
    and the members over L/limit. member_forces_along_length: peak values with
    their member, case and position. plate_forces: peak moments and shears per
    unit width. plate_stresses: peak von Mises stress and the plates over the
    stress limit. plate_corner_forces: peak corner moments and shears.
    static_check: worst equilibrium residual and the load cases out of balance.
    """
    async def work() -> dict[str, Any]:
        if units:
            resolve_preset(units)
        spec = resolve_result_type(result_type)
        if spec.name not in _SUMMARISERS:
            raise ValidationError(f"get_analysis_summary does not summarise '{result_type}'.",
                                  hint=f"It takes: {', '.join(_SUMMARISERS)}.")
        chosen = _normalise_filters(filters, ("node", "member", "plate"))
        options: dict[str, Any] = {}
        if spec.name == "member_deflections" and limit:
            options["limit"] = limit
        data = await _staad("collect_results", result_type=spec.name, load_cases=load_cases,
                            units=units, options=options, **_scope(chosen))
        summary = _SUMMARISERS[spec.name](data, limit=limit, top_n=top_n)
        return {
            "result_type": spec.name,
            "derived_by_server": data["derived"],
            "model_file": data["model_file"],
            "units": data["units"],
            "column_units": data["column_units"],
            "summary": summary,
            "notes": data["notes"],
        }

    return await _respond(work)


@mcp.tool(annotations=READ_ONLY)
async def list_available_outputs(
    search_term: Annotated[str, Field(
        description="Optional text to filter by, e.g. 'drift', 'reaction', 'Output'.")] = "",
) -> dict[str, Any]:
    """Inspect which results and model sections can be queried right now.

    Probes the running STAAD.Pro for the OpenSTAAD functions each result type
    needs and reports, per result type: whether it is ready, why not (no
    analysis yet, no modes extracted, function missing in this version), its
    columns and the filters it accepts. Also lists model sections with counts
    (nodes, members, plates, supports, load cases, sections, materials, modes)
    and the OpenSTAAD sub-objects available. Use it before get_results
    to confirm a result type is supported.
    """
    return await _respond(lambda: _staad("list_available_outputs", search_term=search_term))


# =============================================================================
# Phase 1 tools: build a stable frame from scratch
# =============================================================================
DofName = Literal["FX", "FY", "FZ", "MX", "MY", "MZ"]
LoadTypeName = Literal["dead", "live", "roof_live", "wind", "seismic_h", "seismic_v", "snow",
                       "fluids", "soil", "rain", "ponding", "dust", "traffic", "temperature",
                       "imperfection", "accidental", "flood", "ice", "wind_ice", "crane_hook",
                       "mass", "gravity", "push", "none"]


@mcp.tool(annotations=MODIFIES_MODEL)
async def new_model(
    file_path: Annotated[str, Field(
        min_length=5, description="Full path of the new .std file. It must not exist yet.")],
    units: Annotated[UnitPreset, Field(description="Input units of the new model.")] = "kN_m",
    job_info: Annotated[dict[str, str] | None, Field(
        description="Optional job information: job_name, client, engineer, engineer_date, "
                    "job_number, revision, part, reference, checker, checker_date, approver, "
                    "approval_date, comments.")] = None,
    if_model_open: Annotated[Literal["refuse", "save_then_switch", "switch_without_saving"], Field(
        description="What to do with a model that is already open. 'refuse' (default) changes "
                    "nothing and asks for confirmation.")] = "refuse",
    launch_if_not_running: Annotated[bool, Field(
        description="Start STAAD.Pro when no instance is running.")] = True,
) -> dict[str, Any]:
    """Create a blank STAAD.Pro model (.std) and make it the active model.

    Sets the input units and optional job information, saves the empty model
    and returns the same report as get_model_status. An existing file is never
    overwritten. Next steps are usually create_beam_element, assign_supports,
    define_load_case and run_analysis (with add_perform_analysis_if_missing).
    """
    return await _respond(lambda: _staad(
        "new_model", file_path=file_path, units=units, job_info=job_info,
        if_model_open=if_model_open, launch_if_not_running=launch_if_not_running))


@mcp.tool(annotations=MODIFIES_MODEL)
async def assign_supports(
    node_ids: Annotated[list[int | str], Field(
        min_length=1, description="Node numbers; strings may hold ranges such as '1-5'.")],
    support_type: Annotated[Literal["fixed", "pinned", "fixed_but"], Field(
        description="fixed, pinned, or fixed_but (fixed with released DOFs and/or springs).")],
    released: Annotated[list[DofName] | None, Field(
        description="fixed_but only: directions released completely, e.g. ['MX','MY','MZ'].")] = None,
    springs: Annotated[dict[str, float] | None, Field(
        description="fixed_but only: spring constants by direction, e.g. {'FY': 50000}. "
                    "Translational in force/length, rotational in force-length/rad, in `units`.")
    ] = None,
    units: Annotated[UnitPreset, Field(description="Units of the spring constants.")] = "kN_m",
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Create a support and assign it to nodes, replacing any support already there.

    Every node is read back afterwards: the support type, and for fixed_but the
    released directions. If the model has analysis results the call changes
    nothing and returns status "confirmation_required".
    """
    return await _respond(lambda: _staad(
        "assign_supports", node_ids=node_ids, support_type=support_type, released=released,
        springs=springs, units=units, confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def define_material(
    name: Annotated[str, Field(min_length=1, max_length=24,
                               description="New material name, e.g. 'S355' or 'C30'.")],
    elasticity: Annotated[float, Field(gt=0, description="Young's modulus E, force/length^2.")],
    poisson: Annotated[float, Field(ge=0, lt=0.5, description="Poisson's ratio.")],
    density: Annotated[float, Field(ge=0, description="Weight density, force/length^3 "
                                                      "(e.g. 78.5 kN/m3 for steel).")],
    thermal_coefficient: Annotated[float, Field(description="Coefficient of thermal expansion, "
                                                            "per degree.")] = 1.2e-5,
    damping: Annotated[float, Field(ge=0, lt=1, description="Damping ratio.")] = 0.05,
    shear_modulus: Annotated[float | None, Field(
        gt=0, description="G, force/length^2. Default E / (2 (1 + poisson)).")] = None,
    units: Annotated[UnitPreset, Field(description="Units of E, G and density.")] = "kN_m",
    member_ids: Annotated[list[int | str] | None, Field(
        description="Optional members to assign the material to.")] = None,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Define an isotropic material and optionally assign it to members.

    The material is read back from STAAD.Pro and returned in the units of the
    call. A name that already exists is refused.
    """
    return await _respond(lambda: _staad(
        "define_material", name=name, elasticity=elasticity, poisson=poisson, density=density,
        thermal_coefficient=thermal_coefficient, damping=damping, shear_modulus=shear_modulus,
        units=units, member_ids=member_ids,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def assign_member_specs(
    member_ids: Annotated[list[int | str], Field(
        min_length=1, description="Member numbers; strings may hold ranges such as '5-8'.")],
    release_start: Annotated[list[DofName] | None, Field(
        description="Directions released at the start node, e.g. ['MZ'] for a pin about local z, "
                    "['MY','MZ'] for a pin in both planes.")] = None,
    release_end: Annotated[list[DofName] | None, Field(
        description="Directions released at the end node.")] = None,
    member_type: Annotated[Literal["truss", "tension_only", "compression_only"] | None, Field(
        description="Make the members truss, tension-only or compression-only members.")] = None,
    beta_angle: Annotated[float | None, Field(
        description="Beta angle in degrees (rotation of the section about the member axis).")
    ] = None,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Assign end releases, a member type or a beta angle to members.

    Releases are read back per end, member types and beta angles per member.
    Releases cannot be combined with truss / tension / compression types.
    """
    return await _respond(lambda: _staad(
        "assign_member_specs", member_ids=member_ids, release_start=release_start,
        release_end=release_end, member_type=member_type, beta_angle=beta_angle,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def define_load_case(
    title: Annotated[str, Field(min_length=1, description="Load case title, e.g. 'DEAD'.")],
    load_type: Annotated[LoadTypeName, Field(description="STAAD.Pro load type of the case.")],
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Create a primary load case with a load type and return its number.

    The type is read back. Loads go into it with assign_point_or_member_load
    and add_self_weight; combinations are made with define_combination.
    """
    return await _respond(lambda: _staad(
        "define_load_case", title=title, load_type=load_type,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def add_self_weight(
    load_case: Annotated[str, Field(min_length=1, description="Primary load case number or title.")],
    direction: Annotated[Literal["X", "Y", "Z"], Field(
        description="Global direction of the self-weight.")] = "Y",
    factor: Annotated[float, Field(
        description="Factor on the self-weight; -1 is full weight downward when Y is up.")] = -1.0,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Add a self-weight load to a primary load case (SELFWEIGHT Y -1 by default).

    OpenSTAAD offers no self-weight getter, so the check is the total vertical
    reaction after analysis.
    """
    return await _respond(lambda: _staad(
        "add_self_weight", load_case=load_case, direction=direction, factor=factor,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def define_combination(
    title: Annotated[str, Field(min_length=1, description="Combination title, e.g. '1.2D+1.6L'.")],
    terms: Annotated[list[dict[str, Any]], Field(
        min_length=1, description="Primary cases and factors: "
                                  "[{'load_case': 'DEAD', 'factor': 1.2}, "
                                  "{'load_case': 2, 'factor': 1.6}].")],
    number: Annotated[int | None, Field(
        gt=0, description="Combination number. Default: next free number above 100.")] = None,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Create a load combination from primary load cases and factors.

    The stored terms are read back and returned.
    """
    return await _respond(lambda: _staad(
        "define_combination", title=title, terms=terms, number=number,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def define_repeat_load(
    title: Annotated[str, Field(min_length=1, description="Title of the new load case, e.g. '1.2D+1.6L (P-Delta)'.")],
    terms: Annotated[list[dict[str, Any]], Field(min_length=1, description=(
        "Primary load cases and factors: [{'load_case': 'DEAD' or 1, 'factor': 1.2}, ...]. "
        "Factors come from the designer."))],
    load_type: Annotated[LoadTypeName, Field(
        description="Load type of the new case (STAAD.Pro's LOADTYPE).")] = "none",
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Create a primary load case that is a REPEAT LOAD of other primary cases.

    STAAD.Pro solves a REPEAT LOAD case as one load case, so a P-Delta, direct or buckling
    analysis acts on the combined load (a LOAD COMB only adds separately solved cases). Made
    through OpenSTAAD (Load.AddRepeatLoad); the case gets the next free number. To turn the
    existing LOAD COMB cases into REPEAT LOAD cases with the same numbers, use set_analysis_type
    with combinations='repeat_load' instead.
    """
    return await _respond(lambda: _staad(
        "define_repeat_load", title=title, terms=terms, load_type=load_type,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def check_stability(
    save_before_run: Annotated[bool, Field(description="Save the .std file first.")] = True,
    confirm_overwrite_results: Annotated[bool, Field(
        description="Set true to re-run when results already exist.")] = False,
    add_perform_analysis_if_missing: Annotated[bool, Field(
        description="Add a PERFORM ANALYSIS command (and save) when the model has none.")] = False,
) -> dict[str, Any]:
    """Run the analysis and report whether the structure is stable.

    Returns stable true/false, the nodes and directions STAAD.Pro reports as
    unstable, and the warning and error lines of the analysis output.
    """
    return await _respond(lambda: _staad(
        "check_stability", save_before_run=save_before_run,
        confirm_overwrite_results=confirm_overwrite_results,
        add_perform_analysis_if_missing=add_perform_analysis_if_missing))


# =============================================================================
# Phase 2 tools: batch geometry, plates, plate loads, editing, groups, selection
# =============================================================================
Point = Annotated[list[float], Field(min_length=3, max_length=3, description="[x, y, z]")]
MAX_ITEMS = Annotated[int | None, Field(
    gt=0, description="Upper limit on what this call may create (the server cap "
                      "STAAD_MCP_MAX_BATCH, default 5000, still applies).")]
CONFIRM = Annotated[bool, Field(description="Set true to proceed when the model has analysis "
                                            "results.")]


@mcp.tool(annotations=MODIFIES_MODEL)
async def create_nodes(
    coordinates: Annotated[list[Point], Field(min_length=1, description="Node coordinates.")],
    units: Annotated[UnitPreset, Field(description="Units of the coordinates.")] = "kN_m",
    reuse_existing: Annotated[bool, Field(
        description="Reuse an existing node within 1 mm instead of creating a duplicate.")] = True,
    max_items: MAX_ITEMS = None,
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Create many nodes in one call and return their numbers, in input order.

    Every new node's coordinates are read back.
    """
    return await _respond(lambda: _staad(
        "create_nodes", coordinates=coordinates, units=units, reuse_existing=reuse_existing,
        max_items=max_items, confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def create_members(
    node_pairs: Annotated[list[list[int]] | None, Field(
        description="Member end nodes: [[start, end], ...].")] = None,
    point_pairs: Annotated[list[list[Point]] | None, Field(
        description="Member end points: [[[x,y,z],[x,y,z]], ...]; nodes within 1 mm are "
                    "reused.")] = None,
    section_name: Annotated[str | None, Field(
        description="Section for all new members, resolved like create_beam_element.")] = None,
    section_table: Annotated[str | None, Field(description="Steel table, e.g. 'European'.")] = None,
    material_name: Annotated[str | None, Field(description="Material for all new members.")] = None,
    units: Annotated[UnitPreset, Field(description="Units of point_pairs.")] = "kN_m",
    max_items: MAX_ITEMS = None,
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Create many members in one call; one section and material are assigned to all.

    Pairs that already have a member are skipped and reported. Incidence,
    section and material are read back.
    """
    return await _respond(lambda: _staad(
        "create_members", node_pairs=node_pairs, point_pairs=point_pairs,
        section_name=section_name, section_table=section_table, material_name=material_name,
        units=units, max_items=max_items, confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def generate_frame_grid(
    x_spacings: Annotated[list[float], Field(min_length=1, description="Bay widths along X.")],
    storey_heights: Annotated[list[float], Field(min_length=1, description="Storey heights (Y up).")],
    z_spacings: Annotated[list[float] | None, Field(
        description="Bay widths along Z; omit for a plane frame.")] = None,
    origin: Annotated[Point | None, Field(description="Grid origin.")] = None,
    column_section: Annotated[str | None, Field(description="Section for columns.")] = None,
    beam_section: Annotated[str | None, Field(description="Section for beams.")] = None,
    section_table: Annotated[str | None, Field(description="Steel table, e.g. 'European'.")] = None,
    material_name: Annotated[str | None, Field(description="Material for all members.")] = None,
    base_support: Annotated[Literal["fixed", "pinned"] | None, Field(
        description="Support at the base nodes, or null for none.")] = "fixed",
    group_prefix: Annotated[str, Field(
        description="Prefix for the groups created (COLUMNS, BEAMS_X, BEAMS_Z, BASE).")] = "",
    units: Annotated[UnitPreset, Field(description="Units of spacings and origin.")] = "kN_m",
    max_items: MAX_ITEMS = None,
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Build a regular frame: bays x storeys (x frames along Z) from spacings.

    Creates the nodes, columns and beams, assigns sections and material, puts
    the base support on, and creates groups _COLUMNS, _BEAMS_X, _BEAMS_Z and
    _BASE so later calls can target them.
    """
    return await _respond(lambda: _staad(
        "generate_frame_grid", x_spacings=x_spacings, storey_heights=storey_heights,
        z_spacings=z_spacings, origin=origin or [0.0, 0.0, 0.0], column_section=column_section,
        beam_section=beam_section, section_table=section_table, material_name=material_name,
        base_support=base_support, group_prefix=group_prefix, units=units, max_items=max_items,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def create_plates(
    regions: Annotated[list[dict[str, Any]] | None, Field(
        description="Meshed quadrilaterals: [{'corners': [A, B, C, D], 'mesh_size': 0.5} or "
                    "{'corners': [...], 'divisions': [n_AB, n_AD]}, 'name': optional]. Corners go "
                    "in order around the region; local z follows AB x AD.")] = None,
    incidences: Annotated[list[list[int]] | None, Field(
        description="Explicit plates as 3 or 4 node numbers each.")] = None,
    thickness: Annotated[float | list[float] | None, Field(
        description="Thickness for all new plates (one value, or four corner values).")] = None,
    material_name: Annotated[str | None, Field(description="Material for all new plates.")] = None,
    group: Annotated[str | None, Field(description="Put the new plates in this group.")] = None,
    units: Annotated[UnitPreset, Field(description="Units of corners and thickness.")] = "kN_m",
    max_items: MAX_ITEMS = None,
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Create plates: meshed rectangles/quadrilaterals from 4 corners, or explicit incidences.

    Several regions in one call share nodes along common edges. Returns per
    region the plates, local z direction and the node lists of its four edges
    (handy for supports). Incidence, thickness and material are read back.
    """
    return await _respond(lambda: _staad(
        "create_plates", regions=regions, incidences=incidences, thickness=thickness,
        material_name=material_name, group=group, units=units, max_items=max_items,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def assign_plate_thickness(
    thickness: Annotated[float | list[float], Field(description="One value or four corner values.")],
    plate_ids: Annotated[list[int | str] | None, Field(description="Plate numbers or ranges.")] = None,
    group: Annotated[str | None, Field(description="Or a plate group name.")] = None,
    material_name: Annotated[str | None, Field(description="Also assign this material.")] = None,
    units: Annotated[UnitPreset, Field(description="Units of the thickness.")] = "kN_m",
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Create a plate thickness property (and optionally a material) and assign it; read back."""
    return await _respond(lambda: _staad(
        "assign_plate_thickness", plate_ids=plate_ids, group=group, thickness=thickness,
        material_name=material_name, units=units,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def assign_plate_pressure(
    load_case: Annotated[str, Field(min_length=1, description="Primary load case number or title.")],
    plate_ids: Annotated[list[int | str] | None, Field(description="Plate numbers or ranges.")] = None,
    group: Annotated[str | None, Field(description="Or a plate group name.")] = None,
    mode: Annotated[Literal["uniform", "hydrostatic"], Field(
        description="uniform pressure, or hydrostatic: linear with depth below free_surface.")
    ] = "uniform",
    pressure: Annotated[float | None, Field(description="uniform: pressure (force/length^2).")
    ] = None,
    direction: Annotated[Literal["local_z", "local_x", "local_y", "GX", "GY", "GZ"], Field(
        description="Direction of the pressure. Hydrostatic needs local_z.")] = "local_z",
    push_away_from: Annotated[Point | None, Field(
        description="local_z only: a point inside the tank or room; each plate's sign is set so "
                    "the pressure pushes away from it (outward).")] = None,
    fluid_unit_weight: Annotated[float | None, Field(
        description="hydrostatic: unit weight of the liquid (force/length^3), e.g. 10 kN/m3.")
    ] = None,
    free_surface: Annotated[float | None, Field(
        description="hydrostatic: liquid level, a coordinate on vertical_axis.")] = None,
    vertical_axis: Annotated[Literal["X", "Y", "Z"], Field(description="Vertical axis.")] = "Y",
    units: Annotated[UnitPreset, Field(description="Units of all values.")] = "kN_m",
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Apply a uniform or hydrostatic pressure to plates in a primary load case.

    Hydrostatic pressure is p = unit weight x (free_surface - level), varying
    linearly over every plate (STAAD.Pro writes it as TRAP JT corner
    pressures). Uniform pressures are read back; OpenSTAAD 2025 cannot read
    hydrostatic loads back, which the response states.
    """
    return await _respond(lambda: _staad(
        "assign_plate_pressure", load_case=load_case, plate_ids=plate_ids, group=group,
        mode=mode, pressure=pressure, direction=direction, push_away_from=push_away_from,
        fluid_unit_weight=fluid_unit_weight, free_surface=free_surface,
        vertical_axis=vertical_axis, units=units,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def edit_geometry(
    action: Annotated[Literal["delete_nodes", "delete_members", "delete_plates", "split_member",
                              "split_member_equal", "merge_duplicate_nodes"],
                      Field(description="What to do.")],
    ids: Annotated[list[int | str] | None, Field(
        description="Entities to delete, or [member] to split.")] = None,
    distances: Annotated[list[float] | None, Field(
        description="split_member: distances from the member start where it is split.")] = None,
    parts: Annotated[int | None, Field(ge=2, description="split_member_equal: number of parts.")
    ] = None,
    tolerance: Annotated[float, Field(
        gt=0, description="merge_duplicate_nodes: distance within which nodes merge.")] = 0.001,
    units: Annotated[UnitPreset, Field(description="Units of distances and tolerance.")] = "kN_m",
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Delete nodes, members or plates; split a member; or merge coincident nodes.

    Nodes still used by members or plates are not deleted. Every change is
    checked against the model afterwards.
    """
    return await _respond(lambda: _staad(
        "edit_geometry", action=action, ids=ids, distances=distances, parts=parts,
        tolerance=tolerance, units=units, confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def manage_groups(
    action: Annotated[Literal["create", "list", "members"], Field(description="What to do.")],
    name: Annotated[str | None, Field(description="Group name (a leading _ is added).")] = None,
    entity_type: Annotated[Literal["node", "member", "plate", "solid"] | None, Field(
        description="create: what the group holds.")] = None,
    ids: Annotated[list[int | str] | None, Field(description="create: the entities.")] = None,
    confirm_invalidate_results: CONFIRM = False,
) -> dict[str, Any]:
    """Create a group, list all groups, or read a group's entities.

    Groups let later calls target "COLUMNS" or "WALL_N" (plate tools take a
    group name directly).
    """
    return await _respond(lambda: _staad(
        "manage_groups", action=action, name=name, entity_type=entity_type, ids=ids,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=READ_ONLY)
async def get_selection() -> dict[str, Any]:
    """Return the nodes, members and plates currently selected in the STAAD.Pro window."""
    return await _respond(lambda: _staad("get_selection"))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                      openWorldHint=False))
async def set_selection(
    entity_type: Annotated[Literal["node", "member", "plate"], Field(description="Entity type.")],
    ids: Annotated[list[int | str] | None, Field(description="Entities to select.")] = None,
    mode: Annotated[Literal["replace", "add", "clear"], Field(
        description="replace the selection, add to it, or clear it.")] = "replace",
) -> dict[str, Any]:
    """Select entities in the STAAD.Pro window so the user can see them. The model is unchanged."""
    return await _respond(lambda: _staad("set_selection", entity_type=entity_type, ids=ids,
                                         mode=mode))


@mcp.tool(annotations=READ_ONLY)
async def inspect_topology(
    query: Annotated[Literal["members_at_node", "orphan_nodes", "free_plate_edges",
                             "duplicate_nodes"], Field(description="What to check.")],
    ids: Annotated[list[int | str] | None, Field(
        description="members_at_node: nodes; free_plate_edges: plates (default all).")] = None,
    tolerance: Annotated[float, Field(gt=0, description="duplicate_nodes: tolerance.")] = 0.001,
    units: Annotated[UnitPreset, Field(description="Units of the tolerance.")] = "kN_m",
    max_items: Annotated[int, Field(ge=1, le=2000, description="Items to return.")] = 200,
) -> dict[str, Any]:
    """Topology checks: members at nodes, unconnected nodes, free plate edges, duplicate nodes.

    Free plate edges show where a mesh is not connected (or its real
    boundary); duplicate nodes can then be merged with edit_geometry.
    """
    return await _respond(lambda: _staad(
        "inspect_topology", query=query, ids=ids, tolerance=tolerance, units=units,
        max_items=max_items))


# =============================================================================
# Phase 4: advanced analysis and steel design
# =============================================================================
@mcp.tool(annotations=READ_ONLY)
async def get_analysis_setup() -> dict[str, Any]:
    """What the model's input file says about analysis and design: the analysis command,
    modal settings, LOAD COMB / REPEAT LOAD counts and steel design blocks, and whether the
    current results are stale (the input was edited after the last analysis)."""
    return await _respond(lambda: _staad("get_analysis_setup"))


@mcp.tool(annotations=MODIFIES_MODEL)
async def set_analysis_type(
    analysis: Annotated[Literal["linear", "pdelta", "buckling", "modal", "direct"], Field(
        description="linear = PERFORM ANALYSIS; pdelta = second order (PDELTA n ANALYSIS); "
                    "buckling = PERFORM BUCKLING ANALYSIS; modal = frequencies and mode "
                    "shapes, run with the existing linear or P-Delta analysis; direct = AISC 360 "
                    "Direct Analysis Method (DEFINE DIRECT ANALYSIS table + PERFORM DIRECT "
                    "ANALYSIS); needs direct_definition.")],
    iterations: Annotated[int, Field(ge=0, le=100, description=(
        "pdelta: number of iterations (STAAD.Pro 2025 has no converged mode any more; 10 to "
        "30 is usual). Not used with geometric_stiffness."))] = 10,
    delta: Annotated[Literal["small", "large"], Field(description=(
        "pdelta: 'small' includes member (P-small-delta) and storey (P-large-delta) effects; "
        "'large' only the storey effect."))] = "small",
    geometric_stiffness: Annotated[bool, Field(
        description="pdelta: use the KG (geometric stiffness) formulation.")] = False,
    buckling_steps: Annotated[int | None, Field(ge=1, le=200, description=(
        "buckling: maximum iterations of STAAD's buckling solver (MAXSTEP). Omit for "
        "STAAD's default (20); raise it if get_buckling_factors reports no convergence."))
    ] = None,
    modes: Annotated[int, Field(ge=1, le=500, description="modal: number of modes.")] = 6,
    mass_case: Annotated[str | int | None, Field(description=(
        "modal: primary load case (number or title) whose loads are the masses, applied in "
        "each direction they act, e.g. SELFWEIGHT X 1 / Y 1 / Z 1."))] = None,
    combinations: Annotated[Literal["keep", "repeat_load"], Field(description=(
        "repeat_load turns every algebraic LOAD COMB into a REPEAT LOAD case with the same "
        "number, title and factors, so a P-Delta or buckling analysis solves the combined "
        "load. 'keep' leaves them (STAAD then adds separately solved cases)."))] = "keep",
    clear_modal: Annotated[bool, Field(
        description="Remove the modal settings (CUT OFF MODE SHAPE, MODAL CALCULATION).")] = False,
    print_option: Annotated[Literal["LOAD DATA", "STATICS CHECK", "STATICS LOAD", "BOTH", "ALL"]
                            | None, Field(description="Optional PRINT option.")] = None,
    direct_method: Annotated[Literal["LRFD", "ASD"] | None, Field(description=(
        "direct: LRFD or ASD, as the designer states; omitted = STAAD.Pro's default."))] = None,
    direct_options: Annotated[dict[str, Any] | None, Field(description=(
        "direct: optional PERFORM DIRECT ANALYSIS settings, only those given are written: "
        "tau_tolerance (TAUTOL), displacement_tolerance (DISPTOL), direct_iterations "
        "(ITERDIRECT), reduced_ei (REDUCEDEI), pdelta_iterations (PDITER), tau_b_iterations "
        "(true = TBITER)."))] = None,
    direct_definition: Annotated[dict[str, Any] | None, Field(description=(
        "direct: the DEFINE DIRECT ANALYSIS table, values from the designer: 'flex' {'value': "
        "initial tau-b, 'members': [...]}, 'axial' {'members': [...]} (axial stiffness "
        "reduction); members omitted = ALL. STAAD.Pro 2025 takes the yield strength from the "
        "material (STRENGTH FY; 36 ksi if none) and drops FYLD / NOTIONAL LOAD FACTOR from this "
        "table, so they are refused; the answer lists each material's yield strength."))] = None,
    units: Annotated[UnitPreset, Field(
        description="direct: the UNIT line the table is written in (kN_m).")] = "kN_m",
    route: Annotated[Literal["input_file", "api"], Field(description=(
        "input_file (default, verified on STAAD.Pro 2025) edits the saved .std; api replaces "
        "the command through OpenSTAAD (DeleteAllAnalysisCommands + Perform*) for linear, "
        "pdelta and buckling, reads the file back, and falls back to the input file if "
        "STAAD.Pro wrote anything else."))] = "input_file",
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Set the analysis the model runs: linear, P-Delta, buckling, modal or the AISC 360 Direct
    Analysis Method.

    Edits the saved input file (route input_file): a backup <model>.std.mcp.bak is kept, the
    model is reloaded, and the edit is undone if the entity counts change or STAAD.Pro does
    not keep it. Returns the diff. Only a model with one analysis stage is edited (no CHANGE /
    LOAD LIST stages). Direct analysis writes the DEFINE DIRECT ANALYSIS table before the first
    load (in `units`, the units in force are restored after it) and PERFORM DIRECT ANALYSIS.
    Run run_analysis next.
    """
    return await _respond(lambda: _staad(
        "set_analysis_type", analysis=analysis, iterations=iterations, delta=delta,
        geometric_stiffness=geometric_stiffness, buckling_steps=buckling_steps, modes=modes,
        mass_case=mass_case, combinations=combinations, clear_modal=clear_modal,
        print_option=print_option, direct_method=direct_method, direct_options=direct_options,
        direct_definition=direct_definition, units=units, route=route,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def define_steel_design(
    code: Annotated[str | None, Field(description=(
        "Design code: 'AISC 360-16', 'AISC 360-10', 'EN 1993-1-1' (EC3) or 'BS 5950'. Omit to "
        "keep the model's current code, or AISC 360-16 if it has no design yet. Naming another "
        "code switches the existing check to it."))] = None,
    parameters: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Design parameters to set, each {'parameter': 'FYLD', 'value': 275000, 'members': [ids "
        "or group names] or omitted for all}. Stress and length values are in `units` (kN_m: "
        "kN/m2 and m). Only what you list is written; everything else is STAAD.Pro's default "
        "for the code. Per code: AISC FYLD FU KY KZ LY LZ UNT UNB CB RATIO MAIN NSF DFF CMY "
        "CMZ TRACK BEAM DJ1 DJ2 STP; EN 1993-1-1 PY KY KZ LY LZ C1 RATIO MAIN NSF DFF TRACK "
        "BEAM DJ1 DJ2; BS 5950 PY KY KZ LY LZ UNL RATIO MAIN NSF DFF TRACK BEAM DJ1 DJ2."))
    ] = None,
    command: Annotated[Literal["check_code", "select", "select_optimized"] | None, Field(
        description="check_code reports unity ratios of the current sections; select "
                    "proposes sections (the model keeps its sections). Omit to keep the "
                    "current command (check_code if none).")] = None,
    members: Annotated[list[int | str] | None, Field(description=(
        "Members (ids, ranges or group names) the CHECK CODE / SELECT applies to; omit to keep "
        "the current ones (all if none), also when the command changes; [] for all members."))] = None,
    units: Annotated[UnitPreset, Field(description="Units of stress and length values.")] = "kN_m",
    keep_existing_parameters: Annotated[bool, Field(description=(
        "Carry the current design block's parameters, members and command over (used when "
        "switching codes): the yield stress is renamed FYLD <-> PY with the same value; "
        "parameters the new code does not take are dropped and listed."))] = True,
    replace_existing: Annotated[bool, Field(
        description="Replace the current design block (false adds a second block).")] = True,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Set up, change or switch the model's steel design. STAAD.Pro's own design engine does
    the check when run_analysis runs; this tool only writes the design commands (the
    PARAMETER block the STAAD.Pro design dialog writes) and never computes a ratio.

    Default code AISC 360-16. Switching code keeps the parameters that carry over. The edit
    is made in the .std file with a backup, reload and verification; the response shows the
    block, a diff and what was carried over. See get_design_settings for the current code and
    the codes available. Then run_design and get_design_results.
    """
    return await _respond(lambda: _staad(
        "define_steel_design", code=code, parameters=parameters, command=command,
        members=members, units=units, keep_existing_parameters=keep_existing_parameters,
        replace_existing=replace_existing,
        confirm_invalidate_results=confirm_invalidate_results))


def _design_summary(data: dict[str, Any], limit: float) -> dict[str, Any]:
    rows = data["records"]
    def brief(r: dict[str, Any]) -> dict[str, Any]:
        out = {k: r.get(k) for k in ("member", "profile", "ratio", "status", "clause",
                                      "load_case")}
        if r.get("design_section"):
            out["design_section"] = r["design_section"]
        return out
    ranked = sorted(rows, key=lambda r: r["ratio"], reverse=True)
    clauses: dict[str, dict[str, Any]] = {}
    for r in ranked:
        entry = clauses.setdefault(r.get("clause") or "?", {"clause": r.get("clause"), "members": 0,
                                                            "max_ratio": r["ratio"],
                                                            "governing_member": r["member"]})
        entry["members"] += 1
    return {
        "codes": data["codes"],
        "members_checked": len(rows),
        "members_failing": [brief(r) for r in ranked if r.get("status") == "FAIL"][:50],
        "count_failing": sum(1 for r in rows if r.get("status") == "FAIL"),
        "ratio_limit": limit,
        "members_over_limit": [brief(r) for r in ranked if r["ratio"] > limit][:50],
        "count_over_limit": sum(1 for r in rows if r["ratio"] > limit),
        "governing": brief(ranked[0]) if ranked else None,
        "by_clause": sorted(clauses.values(), key=lambda c: c["max_ratio"], reverse=True),
    }


@mcp.tool(annotations=READ_ONLY)
async def get_steel_design_results(
    view: Annotated[Literal["summary", "table"], Field(description=(
        "summary: governing member, failing members, members over ratio_limit and the "
        "governing clauses grouped; table: one row per member, highest ratio first."))] = "summary",
    members: Annotated[list[int | str] | None, Field(
        description="Members to report (ids or ranges); omit for every designed member.")] = None,
    ratio_limit: Annotated[float, Field(gt=0, description=(
        "Review threshold for the summary (members above it are listed).")) ] = 0.9,
    only_failing: Annotated[bool, Field(description="table: only members that fail.")] = False,
    units: Annotated[UnitPreset, Field(description="Units of the forces in the table.")] = "kN_m",
    max_rows: Annotated[int, Field(ge=1, le=5000, description="table: rows returned.")] = 100,
    export_csv: Annotated[Literal["auto", "always", "never"], Field(
        description="Write the whole table to CSV (auto = when truncated).")] = "auto",
) -> dict[str, Any]:
    """Steel code-check results computed by STAAD.Pro's design engine during run_analysis:
    unity ratio, PASS/FAIL, governing clause, critical load case, location and forces per
    member. Nothing is recomputed here.

    The ratio is OpenSTAAD's (GetMemberSteelDesignRatio); clause, load case and forces are
    read from the .ANL output, and any member where the two disagree is listed in
    'mismatches'. Where STAAD.Pro answers Output.GetMemberSteelDesignResults, each row also
    carries 'api_check' (its outputs as returned, and whether the output file's ratio is among
    them; members where it is not are in 'api_mismatches'), and 'design_section' is the section
    the design checked or selected (GetMemberDesignSectionName). FX is negative in compression.
    """
    async def work() -> dict[str, Any]:
        data = await _staad("steel_design_results", members=members, units=units,
                            ratio_limit=ratio_limit)
        out: dict[str, Any] = {"output_file": data["output_file"], "units": data["units"],
                               "mismatches": data["mismatches"],
                               "api_design_results": data.get("api_design_results"),
                               "api_mismatches": data.get("api_mismatches", []),
                               "members_without_design": data["members_without_design"]}
        if view == "summary":
            out["summary"] = _design_summary(data, ratio_limit)
            return out
        records = [r for r in data["records"] if not only_failing or r.get("status") == "FAIL"]
        shaped = _shape_table({
            "result_type": "steel_design", "derived": False, "model_file": data["model_file"],
            "units": data["units"], "column_units": {"FX FY FZ": "force", "MX MY MZ":
                                                     "force x length", "location": "length"},
            "id_columns": ["member"], "load_case_titles": {},
            "value_columns": ["ratio", "status", "clause", "load_case", "profile", "location",
                              "FX", "FY", "FZ", "MX", "MY", "MZ", "ratio_report", "ratio_source",
                              "code", "design_section"],
            "records": records, "notes": []},
            {"sort_by": "ratio", "order": "desc"}, max_rows, export_csv)
        shaped.pop("load_case_titles", None)
        out.update(shaped)
        return out
    return await _respond(work)


@mcp.tool(annotations=READ_ONLY)
async def get_buckling_factors() -> dict[str, Any]:
    """Buckling load factors after a buckling analysis (set_analysis_type 'buckling').

    One factor per load case: the applied loads times the factor is the elastic critical
    load. STAAD.Pro's standard buckling solver bisects, so lower_bound and upper_bound
    bracket the value; 'converged' is false if it ran out of steps (raise buckling_steps).
    The eigen buckling solver needs a STAAD.Pro Advanced licence.
    """
    return await _respond(lambda: _staad("buckling_factors"))



# =============================================================================
# Phase 5: the input file, job information, pictures and reports
# =============================================================================
@mcp.tool(annotations=READ_ONLY)
async def read_input_file(
    block: Annotated[str | None, Field(description=(
        "A block name from the outline ('LOAD 3', 'DEFINE WIND LOAD', 'JOINT COORDINATES', "
        "'START CONCRETE'). Omit for the outline of the whole file."))] = None,
    occurrence: Annotated[int, Field(ge=1, description="Which block of that name.")] = 1,
    start_line: Annotated[int | None, Field(ge=1, description=(
        "Return lines from this line number instead (with max_lines)."))] = None,
    max_lines: Annotated[int, Field(ge=1, le=2000, description="Lines (or outline rows) returned.")] = 200,
) -> dict[str, Any]:
    """The model's .std input file as last saved: an outline of its blocks (name, first line,
    number of lines), one block's lines, or a range of lines. Nothing is saved or changed."""
    return await _respond(lambda: _staad("read_input_file", block=block, occurrence=occurrence,
                                         start_line=start_line, max_lines=max_lines))


@mcp.tool(annotations=MODIFIES_MODEL)
async def apply_std_commands(
    operation: Annotated[Literal["add_definition", "replace_definition", "add_to_load_case",
                                 "set_concrete_design", "remove_block"], Field(description=(
        "add_definition / replace_definition: one DEFINE <wind | seismic code | snow> LOAD, "
        "DEFINE REFERENCE LOADS, DEFINE TIME HISTORY or DEFINE ENVELOPE block, placed before "
        "the first primary load case. add_to_load_case: loading items that use a definition "
        "(WIND LOAD X 1 TYPE 1, SPECTRUM ..., UBC LOAD X 1, NOTIONAL LOAD, ...) with their data "
        "lines, at the end of an existing primary load case. set_concrete_design: the START "
        "CONCRETE DESIGN ... END CONCRETE DESIGN block (placed before FINISH, replacing any). "
        "remove_block: one such definition or the concrete design block."))],
    lines: Annotated[list[str] | None, Field(description=(
        "The STAAD commands, one statement per line, exactly as STAAD.Pro reads them. Every "
        "value comes from the designer; the server fills in nothing."))] = None,
    load_case: Annotated[str | None, Field(description="add_to_load_case: number or title.")] = None,
    block: Annotated[str | None, Field(description="remove_block: the block name from "
                                                   "read_input_file's outline.")] = None,
    occurrence: Annotated[int, Field(ge=1)] = 1,
    units: Annotated[UnitPreset | None, Field(description=(
        "The units the numbers in `lines` are in: written as a UNIT line before them, and the "
        "units in force are restored after. Required when the lines hold numbers (except "
        "add_to_load_case, where the case's units apply if omitted)."))] = None,
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Write STAAD commands that OpenSTAAD has no call for (wind and seismic definitions and
    loading, response spectra, snow, reference loads, concrete design) into the input file.

    Only the blocks listed under `operation` are written; geometry, properties, load cases,
    analysis commands, FINISH and INCLUDE are refused (they have their own tools). A backup
    <model>.std.mcp.bak is kept; the model is reloaded; the edit is undone if the entity
    counts change, if STAAD.Pro reports the file cannot be read, or if any written line is
    missing after STAAD.Pro saves the file again. Returns the diff. Run run_analysis next.
    """
    return await _respond(lambda: _staad(
        "apply_std_commands", operation=operation, lines=lines, load_case=load_case,
        block=block, occurrence=occurrence, units=units,
        confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=MODIFIES_MODEL)
async def set_job_info(
    fields: Annotated[dict[str, str], Field(description=(
        "Any of: job_name, client, engineer, engineer_date, job_number, revision, part, "
        "reference, checker, checker_date, approver, approval_date, comments. Fields not given "
        "keep their text."))],
    confirm_invalidate_results: Annotated[bool, Field(
        description="Set true to proceed when the model has analysis results.")] = False,
) -> dict[str, Any]:
    """Set the job information (STAAD.Pro's START JOB INFORMATION block) through
    Root.SetFullJobInfo and read it back. STAAD.Pro treats this as a model change: on a model
    with results it needs allow_unlock: true."""
    return await _respond(lambda: _staad("set_job_info", fields=fields,
                                         confirm_invalidate_results=confirm_invalidate_results))


@mcp.tool(annotations=READ_ONLY)
async def capture_view(
    view: Annotated[Literal["isometric", "front", "back", "left", "right", "top", "bottom"],
                    Field(description="View direction.")] = "isometric",
    show: Annotated[list[Literal["loads", "displacement", "bending_y", "bending_z", "shear_y",
                                 "shear_z", "axial", "rendered", "sections", "beam_stress",
                                 "mode_shape"]] | None, Field(description=(
        "Diagrams to draw: loads of the active case, results of the active case (need an "
        "analysis), rendered or outlined sections. Omit for the plain model."))] = None,
    load_case: Annotated[str | None, Field(description=(
        "The load case the loads or results are drawn for (made the active case)."))] = None,
    image_format: Annotated[Literal["jpg", "bmp", "tif", "tga"], Field()] = "jpg",
    file_name: Annotated[str | None, Field(description="File name stem; a time stamp is added.")] = None,
    scale_factor: Annotated[float, Field(ge=0.01, le=1000, description=(
        "Draw the diagrams this many times larger than STAAD.Pro's own scales (1 = as STAAD.Pro "
        "draws them); STAAD.Pro's scales are restored afterwards."))] = 1.0,
) -> dict[str, Any]:
    """Save a picture of the STAAD.Pro model window (View.ExportView) to
    Documents\\StaadMcp\\views and return its path. The model is not changed; the diagrams that
    were switched on for the picture are switched off again."""
    return await _respond(lambda: _staad("capture_view", view=view, show=show,
                                         load_case=load_case, image_format=image_format,
                                         file_name=file_name, scale_factor=scale_factor))


def _html_value(value: Any, _depth: int = 0) -> str:
    import html
    if _depth > 16:                              # results are a few levels deep; never recurse without end
        return html.escape(str(value)[:500])
    if isinstance(value, dict):
        rows = "".join(f"<tr><th>{html.escape(str(k))}</th><td>{_html_value(v, _depth + 1)}</td></tr>"
                       for k, v in value.items())
        return f"<table class='kv'>{rows}</table>"
    if isinstance(value, list):
        if value and all(isinstance(x, dict) for x in value):
            cols = list(dict.fromkeys(k for x in value for k in x))
            head = "".join(f"<th>{html.escape(str(c))}</th>" for c in cols)
            body = "".join("<tr>" + "".join(f"<td>{_html_value(x.get(c, ''), _depth + 1)}</td>" for c in cols)
                           + "</tr>" for x in value)
            return f"<table><tr>{head}</tr>{body}</table>"
        return html.escape(", ".join(str(x) for x in value))
    return html.escape("" if value is None else str(value))


@mcp.tool(annotations=READ_ONLY)
async def export_report(
    title: Annotated[str, Field(description="Report title.")],
    summaries: Annotated[list[str] | None, Field(description=(
        "get_analysis_summary result types to include (support_reactions, node_displacements, "
        "member_force_envelope, static_check, ...)."))] = None,
    tables: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Result tables: [{'result_type': ..., 'load_cases_or_combos': [...], 'filters': {...}, "
        "'max_rows': 50}]."))] = None,
    load_cases: Annotated[list[str] | None, Field(description="Load cases for the summaries.")] = None,
    include_design: Annotated[bool, Field(description="Add the steel design results.")] = False,
    views: Annotated[list[dict[str, Any]] | None, Field(description=(
        "Pictures: [{'view': 'isometric', 'show': ['loads'], 'load_case': '1'}, ...] "
        "(capture_view arguments)."))] = None,
    units: Annotated[UnitPreset, Field()] = "kN_m",
) -> dict[str, Any]:
    """Write a self-contained HTML report (Documents\\StaadMcp\\reports) of what STAAD.Pro has
    computed: job information, model counts, the result summaries and tables asked for, the
    steel design results and pictures of the model. Every number is read from STAAD.Pro by the
    other tools; the report adds no checks or conclusions of its own. Open it in a browser and
    print to PDF if a PDF is needed."""
    import base64
    import html
    import safety
    status = await get_model_status()
    if status.get("status") != "ok":
        return status

    async def work() -> dict[str, Any]:
        job = await _respond(lambda: _staad("read_input_file", block="START JOB"))
        parts = [f"<h1>{html.escape(title)}</h1>",
                 f"<p class='meta'>Model: {html.escape(str(status.get('model_file')))}<br>"
                 f"STAAD.Pro {html.escape(str(status.get('staad_version')))} &middot; generated "
                 f"{time.strftime('%Y-%m-%d %H:%M')} by the STAAD MCP from STAAD.Pro's own "
                 f"results &middot; units: {html.escape(units)}</p>"]
        if job.get("status") == "ok":
            parts.append("<h2>Job information</h2><pre>" +
                         html.escape("\n".join(job.get("lines", []))) + "</pre>")
        parts.append("<h2>Model</h2>" + _html_value(status.get("counts")) +
                     _html_value({"analysis": status.get("analysis_status")}))
        problems: list[str] = []
        for result_type in summaries or []:
            if result_type not in _SUMMARISERS:
                problems.append(f"summary {result_type}: not a result type get_analysis_summary takes "
                                f"({', '.join(_SUMMARISERS)})")
                continue
            out = await get_analysis_summary(result_type=result_type, load_cases=load_cases,
                                             units=units)
            if out.get("status") != "ok":
                problems.append(f"summary {result_type}: {out.get('error', out)}")
                continue
            parts.append(f"<h2>Summary: {html.escape(result_type)}</h2>" +
                         _html_value(out.get("summary")) +
                         f"<p class='units'>Units: {_html_value(out.get('column_units') or out.get('units'))}</p>")
        # The entries of `tables` and `views` are plain objects, so the strict parameter model does
        # not look inside them: each is checked here against the limits of the action it calls.
        for spec in tables or []:
            spec = dict(spec)
            rtype = spec.pop("result_type", None)
            if not rtype or not isinstance(rtype, str):
                problems.append("a table without result_type was skipped")
                continue
            try:
                takes_units = "units" in resolve_result_type(rtype).filters
            except STAADError as exc:
                problems.append(f"table {rtype}: {exc.message}")
                continue
            unknown = sorted(set(spec) - {"load_cases_or_combos", "filters", "max_rows"})
            rows, table_filters, cases = spec.get("max_rows", 50), spec.get("filters"), \
                spec.get("load_cases_or_combos")
            if unknown or isinstance(rows, bool) or not isinstance(rows, int) or not 1 <= rows <= 500 \
                    or not (table_filters is None or isinstance(table_filters, dict)) \
                    or not (cases is None or isinstance(cases, list)):
                problems.append(f"table {rtype}: takes load_cases_or_combos (a list), filters (an "
                                "object) and max_rows (1 to 500)"
                                + (f"; not {unknown}" if unknown else ""))
                continue
            # the report's units, for the result types that take units (modal tables have none to convert)
            out = await query_results_table(
                result_type=rtype, load_cases_or_combos=[str(c) for c in cases] if cases else None,
                filters={**{str(k): str(v) for k, v in (table_filters or {}).items()},
                         **({"units": units} if takes_units else {})},
                max_rows=rows, export_csv="never")
            if out.get("status") != "ok":
                problems.append(f"table {rtype}: {out.get('error', out)}")
                continue
            parts.append(f"<h2>Table: {html.escape(rtype)}</h2>" + _html_value(out.get("rows")) +
                         f"<p class='units'>Units: {_html_value(out.get('column_units'))}"
                         f"{' (cut at max_rows; the full table is in a CSV from get_results)' if out.get('truncated') else ''}</p>")
        if include_design:
            # in the report's units, and never more rows than the report says it shows
            out = await get_steel_design_results(view="table", units=units, max_rows=500,
                                                 export_csv="never")
            if out.get("status") == "ok":
                cut = (f" Showing the {out.get('returned_rows')} highest ratios of "
                       f"{out.get('total_rows')} members; get_design_results gives the rest."
                       if out.get("truncated") else "")
                # the summary the design results action gives (governing member, failing members, clauses)
                brief = await get_steel_design_results(view="summary", units=units)
                parts.append("<h2>Steel design (STAAD.Pro's design engine)</h2>" +
                             (_html_value(brief.get("summary")) if brief.get("status") == "ok" else "") +
                             _html_value(out.get("rows")) +
                             f"<p class='units'>Units: {html.escape(str(out.get('units')))} "
                             f"(forces, moments and location).{html.escape(cut)}</p>")
            else:
                problems.append(f"design: {out.get('error', out)}")
        images = []
        view_keys = ("view", "show", "load_case", "file_name", "scale_factor")
        for spec in views or []:
            unknown = sorted(set(spec) - set(view_keys))
            show, factor = spec.get("show"), spec.get("scale_factor", 1.0)
            if unknown or not isinstance(spec.get("view", "isometric"), str) \
                    or not (show is None or (isinstance(show, list)
                                             and all(isinstance(x, str) for x in show))) \
                    or isinstance(factor, bool) or not isinstance(factor, (int, float)) \
                    or not all(spec.get(k) is None or isinstance(spec.get(k), str)
                               for k in ("load_case", "file_name")):
                problems.append(f"view {spec}: takes the capture_view arguments view, show (a list), "
                                "load_case, file_name and scale_factor (a number)")
                continue
            out = await capture_view(**{k: v for k, v in spec.items() if k in view_keys},
                                     image_format="jpg")
            if out.get("status") != "ok":
                problems.append(f"view {spec}: {out.get('error', out)}")
                continue
            with open(out["image_file"], "rb") as handle:
                data = base64.b64encode(handle.read()).decode("ascii")
            images.append(out["image_file"])
            caption = f"{out['view']} view" + (f", {', '.join(out['shown'])}" if out["shown"] else "") + \
                (f", load case {out['load_case']}" if out.get("load_case") else "")
            parts.append(f"<figure><img src='data:image/jpeg;base64,{data}'>"
                         f"<figcaption>{html.escape(caption)}</figcaption></figure>")
        if problems:
            parts.append("<h2>Not included</h2><ul>" +
                         "".join(f"<li>{html.escape(str(p))}</li>" for p in problems) + "</ul>")
        style = ("body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}"
                 "h1{font-size:22px}h2{font-size:16px;margin-top:28px;border-bottom:1px solid #ccc}"
                 "table{border-collapse:collapse;font-size:12px;margin:6px 0}"
                 "th,td{border:1px solid #ccc;padding:3px 6px;text-align:left;vertical-align:top}"
                 "th{background:#f3f3f3}.meta,.units{color:#555;font-size:12px}"
                 "img{max-width:100%;border:1px solid #ddd}figcaption{font-size:12px;color:#555}")
        doc = (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}"
               f"</title><style>{style}</style></head><body>{''.join(parts)}</body></html>")
        folder = safety.output_root() / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        model = os.path.splitext(os.path.basename(str(status.get("model_file") or "model")))[0]
        path = folder / f"{safety.safe_stem(model + '_' + title)}_{safety.stamp()}.html"
        with safety.staged_file(path) as tmp:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(doc)
        return {"report_file": str(path), "bytes": path.stat().st_size,
                "sections": {"summaries": len(summaries or []), "tables": len(tables or []),
                             "design": include_design, "pictures": len(images)},
                "not_included": problems, "pictures": images}
    # the standard envelope: nothing a table or view entry holds can end the call outside it
    return await _respond(work)
