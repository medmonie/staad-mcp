"""
std_file.py - controlled edits of a STAAD.Pro .std command file (pure text, no COM).

STAAD.Pro 2025's OpenSTAAD can add an analysis command but cannot remove or replace one,
and it has no calls for steel-design parameter blocks, REPEAT LOAD conversion or modal
settings that the engine honours reliably. The bridge therefore edits the saved input file
for those, through the functions here, and reloads the model. Every function takes the
file text and returns the new text; nothing here touches the disk, so all of it is tested
offline.

Each function edits one well-defined part of the file and refuses input it does not fully
understand (several analysis stages, CHANGE commands, SRSS combinations, and so on) rather
than guessing.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence


class StdEditError(ValueError):
    """The requested edit cannot be made safely on this file."""


#: Unit command per unit preset of the bridge (length, force).
UNIT_COMMANDS = {
    "kN_m": "UNIT METER KN",
    "kN_mm": "UNIT MMS KN",
    "MT_m": "UNIT METER MTON",
    "kip_ft": "UNIT FEET KIP",
    "kip_in": "UNIT INCHES KIP",
}

#: Lines that are analysis commands (one STAAD statement each).
_ANALYSIS = re.compile(
    r"^\s*(PERF\w*\s+(ANAL\w*|BUCK\w*|DIRE\w*|NONL\w*|CABL\w*|IMPE\w*|STEA\w*|EIGE\w*)"
    r"|PDEL\w*\b.*\bANAL\w*|NONL\w*\b.*\bANAL\w*)", re.IGNORECASE)
_MULTI_STAGE = re.compile(r"^\s*(CHANGE|LOAD\s+LIST|SET\s+NL|INACTIVE|DELETE\s+MEMB)\b",
                          re.IGNORECASE)
_FINISH = re.compile(r"^\s*FINI\w*", re.IGNORECASE)
_LOAD_HEAD = re.compile(r"^\s*LOAD\s+(\d+)\b(.*)$", re.IGNORECASE)
_COMB_HEAD = re.compile(r"^\s*LOAD\s+COMB\w*\s+(\d+)\s*(.*)$", re.IGNORECASE)
_REPEAT = re.compile(r"^\s*REPEAT\s+LOAD\b", re.IGNORECASE)
_PARAMETER = re.compile(r"^\s*PARAM\w*\b", re.IGNORECASE)
_DESIGN_END = re.compile(r"^\s*(CHECK\s+CODE|SELECT\b|SELECT\s+OPTIM\w*)", re.IGNORECASE)
_UNIT = re.compile(r"^\s*UNIT\b", re.IGNORECASE)
_CUTOFF = re.compile(r"^\s*CUT\s+OFF\s+MODE\b", re.IGNORECASE)
_MODAL = re.compile(r"^\s*MODAL\s+CAL\w*\s+REQ\w*", re.IGNORECASE)
_LOAD_SECTION_START = re.compile(r"^\s*(LOAD\s+\d+|LOAD\s+COMB|LOADING\s+\d+|DEFINE\s+(UBC|IBC|WIND|"
                                 r"1893|REFERENCE|SNOW|AISC|NRC|CFE|TIME|MOVING|ENVEL))",
                                 re.IGNORECASE)


def _lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _join(lines: Sequence[str]) -> str:
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def _logical(lines: Sequence[str], start: int) -> tuple[str, int]:
    """The statement that starts at ``start`` (continuation lines end with '-')."""
    text = lines[start].rstrip()
    end = start
    while text.endswith("-") and end + 1 < len(lines):
        end += 1
        text = text[:-1] + " " + lines[end].strip()
    return text, end


@dataclass
class StdLayout:
    """Where the parts of a .std file are, by line index."""
    lines: list[str]
    analysis: list[int] = field(default_factory=list)
    finish: int | None = None
    multi_stage: list[str] = field(default_factory=list)
    first_load: int | None = None

    @property
    def analysis_commands(self) -> list[str]:
        return [self.lines[i].strip() for i in self.analysis]


def layout(text: str) -> StdLayout:
    lines = _lines(text)
    lay = StdLayout(lines=lines)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if _ANALYSIS.match(line):
            lay.analysis.append(i)
        elif _FINISH.match(line):
            if lay.finish is None:
                lay.finish = i
        elif _MULTI_STAGE.match(line):
            lay.multi_stage.append(stripped)
        if lay.first_load is None and _LOAD_SECTION_START.match(line):
            lay.first_load = i
    return lay


def _single_stage(lay: StdLayout) -> None:
    if lay.multi_stage:
        raise StdEditError(
            "The input file has a multi-stage analysis (" + ", ".join(sorted(set(
                x.split()[0].upper() for x in lay.multi_stage))) + "); changing its analysis "
            "commands automatically could change its meaning.",
        )
    if len(lay.analysis) > 1:
        raise StdEditError(
            f"The input file has {len(lay.analysis)} analysis commands "
            f"({'; '.join(lay.analysis_commands)}); only a single analysis is edited "
            "automatically.")
    if lay.finish is None:
        raise StdEditError("The input file has no FINISH command.")


# --------------------------------------------------------------------------- analysis type
def analysis_command(kind: str, iterations: int = 10, delta: str = "small",
                     geometric_stiffness: bool = False, buckling_steps: int | None = None,
                     print_option: str | None = None, direct: dict | None = None) -> str:
    """The STAAD analysis statement for one analysis type."""
    kind = kind.lower()
    if kind in ("linear", "modal"):
        cmd = "PERFORM ANALYSIS"
    elif kind == "pdelta":
        if geometric_stiffness:
            cmd = "PDELTA KG ANALYSIS"           # the form checked on STAAD.Pro 2025
        else:
            if delta.lower() not in ("small", "large"):
                raise StdEditError("delta must be 'small' or 'large'.")
            cmd = f"PDELTA {int(iterations)} ANALYSIS {delta.upper()}DELTA"
    elif kind == "buckling":
        cmd = "PERFORM BUCKLING ANALYSIS"
        if buckling_steps:
            cmd += f" MAXSTEP {int(buckling_steps)}"
    elif kind == "direct":
        cmd = direct_command(**(direct or {}))
    else:
        raise StdEditError(f"Unknown analysis type '{kind}'.")
    if print_option:
        cmd += f" PRINT {print_option.upper()}"
    return cmd


# --------------------------------------------------------------------------- direct analysis
#: STAAD.Pro's AISC 360 Direct Analysis Method (Technical Reference "Direct Analysis"):
#:   DEFINE DIRECT ANALYSIS / FLEX f list / FYLD f list / AXIAL list / NOTIONAL LOAD FACTOR f / END
#:   PERFORM DIRECT ANALYSIS (LRFD | ASD) (TAUTOL f) (DISPTOL f) (ITERDIRECT i) (REDUCEDEI i)
#:                           (PDITER i) (TBITER) (PRINT option)
_DIRECT_START = re.compile(r"^\s*DEFINE\s+DIRECT\b", re.IGNORECASE)
_BLOCK_END = re.compile(r"^\s*END(\s+DIRECT\b.*)?\s*$", re.IGNORECASE)


def direct_command(method: str | None = None, tau_tolerance: float | None = None,
                   displacement_tolerance: float | None = None,
                   direct_iterations: int | None = None, reduced_ei: int | None = None,
                   pdelta_iterations: int | None = None, tau_b_iterations: bool = False) -> str:
    """PERFORM DIRECT ANALYSIS with only the options the designer gave."""
    parts = ["PERFORM DIRECT ANALYSIS"]
    if method is not None:
        method = str(method).upper()
        if method not in ("LRFD", "ASD"):
            raise StdEditError("The direct analysis method must be LRFD or ASD.")
        parts.append(method)
    for word, value, cast in (("TAUTOL", tau_tolerance, float), ("DISPTOL", displacement_tolerance,
                                                                  float),
                              ("ITERDIRECT", direct_iterations, int), ("REDUCEDEI", reduced_ei, int),
                              ("PDITER", pdelta_iterations, int)):
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise StdEditError(f"The direct analysis option {word} must be a number, not {value!r}.")
            if cast is int and float(value) != int(value):
                raise StdEditError(f"The direct analysis option {word} must be a whole number, not {value!r}.")
            parts.append(f"{word} {cast(value):g}")
    if tau_b_iterations:
        parts.append("TBITER")
    return " ".join(parts)


def _list_words(members: Sequence[int] | None) -> str:
    return "ALL" if not members else "LIST " + compact_ids(members)


def direct_block(flex: dict | None = None, fyld: dict | None = None, axial: dict | None = None,
                 notional_load_factor: float | None = None) -> list[str]:
    """DEFINE DIRECT ANALYSIS ... END from the designer's entries; nothing is defaulted here.

    flex / fyld: {"value": number, "members": [ids] or None for ALL}; axial: {"members": ...};
    fyld's value is in the force and length units of the UNIT line that precedes the block."""
    lines = ["DEFINE DIRECT ANALYSIS"]
    if flex is not None:
        lines += _wrap(f"FLEX {float(flex['value']):g} {_list_words(flex.get('members'))}")
    if fyld is not None:
        lines += _wrap(f"FYLD {float(fyld['value']):g} {_list_words(fyld.get('members'))}")
    if axial is not None:
        lines += _wrap(f"AXIAL {_list_words(axial.get('members'))}")
    if notional_load_factor is not None:
        lines.append(f"NOTIONAL LOAD FACTOR {float(notional_load_factor):g}")
    lines.append("END")
    return lines


def _direct_span(lines: Sequence[str]) -> tuple[int, int] | None:
    for i, line in enumerate(lines):
        if _DIRECT_START.match(line):
            for j in range(i + 1, len(lines)):
                if _BLOCK_END.match(lines[j]):
                    return i, j + 1
            raise StdEditError("The DEFINE DIRECT ANALYSIS table has no END line.")
    return None


def set_direct_block(text: str, block: Sequence[str] | None, unit_command: str | None = None
                     ) -> tuple[str, list[str] | None]:
    """Put the DEFINE DIRECT ANALYSIS table before the first load (replacing any there);
    block None removes it. Returns (new text, the old table or None).

    unit_command is the UNIT line the table's FYLD is written in. When the units in force at
    that point differ, the table is wrapped in that UNIT line and a line restoring the units in
    force, so the loads that follow keep their units."""
    lines = _lines(text)
    span = _direct_span(lines)
    old = None
    if span:
        old = [x.strip() for x in lines[span[0]:span[1]]]
        del lines[span[0]:span[1]]
    if block:
        lay = layout(_join(lines))
        if lay.first_load is None:
            raise StdEditError("The input file has no load cases; DEFINE DIRECT ANALYSIS goes "
                               "before the first load.")
        lines = lay.lines
        insert = list(block)
        if unit_command:
            current = active_unit_before(_join(lines), lay.first_load - 1)
            if current is None:
                raise StdEditError("The input file sets no UNIT before its loads, so the units "
                                   "of FYLD cannot be stated safely.")
            if unit_factors(current) is None:
                raise StdEditError(f"The UNIT line in force before the loads ('{current}') does "
                                   "not name both a length and a force unit, so the units cannot "
                                   "be restored safely after the table.")
            if unit_factors(current) != unit_factors(unit_command):
                insert = [unit_command] + insert + [current]
        lines[lay.first_load:lay.first_load] = insert
    return _join(lines), old


def material_strengths(text: str) -> dict[str, str | None]:
    """Each material of DEFINE MATERIAL with its STRENGTH FY entry as written (value and the
    UNIT in force), or None when it has none (STAAD.Pro's Direct Analysis then uses 36 ksi)."""
    out: dict[str, str | None] = {}
    lines = _lines(text)
    inside, name = False, None
    unit = None
    for line in lines:
        words = line.strip().upper().split()
        if not words:
            continue
        if words[0] == "UNIT":
            unit = line.strip()
        if words[:3] == ["DEFINE", "MATERIAL", "START"]:
            inside = True
            continue
        if inside and words[:3] == ["END", "DEFINE", "MATERIAL"]:
            break
        if not inside:
            continue
        if words[0] == "ISOTROPIC" and len(words) > 1:
            name = line.strip().split(None, 1)[1].strip()
            out[name] = None
        elif name and words[0] == "STRENGTH" and "FY" in words:
            i = words.index("FY")
            if i + 1 < len(words):
                out[name] = words[i + 1] + (f" ({unit})" if unit else "")
    return out


def read_direct_block(text: str) -> list[str] | None:
    lines = _lines(text)
    span = _direct_span(lines)
    return [x.strip() for x in lines[span[0]:span[1]]] if span else None


def set_analysis(text: str, command: str) -> tuple[str, str | None]:
    """Replace the single analysis command (or add one before the design block / FINISH).
    Returns (new text, the command that was replaced or None)."""
    lay = layout(text)
    _single_stage(lay)
    lines = list(lay.lines)
    if lay.analysis:
        idx = lay.analysis[0]
        old = lines[idx].strip()
        lines[idx] = command
        return _join(lines), old
    # No analysis yet: before the first design block after the loads, else before FINISH.
    insert = lay.finish
    for i in range(lay.first_load or 0, lay.finish):
        if _PARAMETER.match(lines[i]):
            insert = i
            while insert > 0 and _UNIT.match(lines[insert - 1]):
                insert -= 1
            break
    lines.insert(insert, command)
    return _join(lines), None


# --------------------------------------------------------------------------- modal
def set_modal(text: str, mass_case: int | None, modes: int) -> str:
    """CUT OFF MODE SHAPE n before the loads, MODAL CALCULATION REQUESTED at the end of the
    mass case; any earlier modal settings are removed. mass_case None removes modal."""
    lines = [x for x in _lines(text) if not (_CUTOFF.match(x) or _MODAL.match(x))]
    if mass_case is None:
        return _join(lines)
    lay = layout(_join(lines))
    lines = lay.lines
    start = None
    for i, line in enumerate(lines):
        mo = _LOAD_HEAD.match(line)
        if mo and not _COMB_HEAD.match(line) and int(mo.group(1)) == int(mass_case):
            start = i
            break
    if start is None:
        raise StdEditError(f"Primary load case {mass_case} is not in the input file.")
    end = start + 1
    while end < len(lines) and not (_LOAD_HEAD.match(lines[end]) or _COMB_HEAD.match(lines[end])
                                    or _ANALYSIS.match(lines[end]) or _FINISH.match(lines[end])
                                    or _LOAD_SECTION_START.match(lines[end])):
        end += 1
    while end - 1 > start and not lines[end - 1].strip():
        end -= 1
    lines.insert(end, "MODAL CALCULATION REQUESTED")
    first = lay.first_load if lay.first_load is not None else start
    lines.insert(first, f"CUT OFF MODE SHAPE {int(modes)}")
    return _join(lines)


# --------------------------------------------------------------------------- combinations
def combinations(text: str) -> list[dict]:
    """LOAD COMB definitions: number, title, kind (algebraic/srss/abs), terms {case: factor}."""
    lines = _lines(text)
    out = []
    i = 0
    while i < len(lines):
        mo = _COMB_HEAD.match(lines[i])
        if not mo:
            i += 1
            continue
        number, rest = int(mo.group(1)), mo.group(2).strip()
        kind = "algebraic"
        first = rest.split()[0].upper() if rest else ""
        if first in ("SRSS", "ABS", "CQC", "ASCE"):
            kind = first.lower()
            rest = rest[len(first):].strip()
        terms: dict[int, float] = {}
        j = i + 1
        while j < len(lines):
            stmt, last = _logical(lines, j)
            tokens = stmt.replace(";", " ").split()
            if not tokens or not re.fullmatch(r"-?\d+", tokens[0]):
                break
            if len(tokens) % 2:
                raise StdEditError(f"Cannot read the terms of LOAD COMB {number}: '{stmt}'.")
            for k in range(0, len(tokens), 2):
                terms[int(tokens[k])] = terms.get(int(tokens[k]), 0.0) + float(tokens[k + 1])
            j = last + 1
        out.append({"number": number, "title": rest, "kind": kind, "terms": terms,
                    "lines": (i, j)})
        i = j
    return out


def combinations_to_repeat_loads(text: str) -> tuple[str, list[int]]:
    """Turn each algebraic LOAD COMB into a REPEAT LOAD primary case with the same number,
    title and factors, so a P-Delta or other nonlinear analysis solves the combined load
    instead of adding up separately solved cases. Returns (text, converted numbers)."""
    combos = combinations(text)
    if not combos:
        return text, []
    bad = [c["number"] for c in combos if c["kind"] != "algebraic"]
    if bad:
        raise StdEditError(f"LOAD COMB {bad} are not algebraic (SRSS/ABS); they cannot become "
                           "REPEAT LOAD cases.")
    numbers = {c["number"] for c in combos}
    for c in combos:
        nested = sorted(set(c["terms"]) & numbers)
        if nested:
            raise StdEditError(f"LOAD COMB {c['number']} refers to other combinations "
                               f"{nested}; expand it first.")
    lines = _lines(text)
    for c in reversed(combos):
        start, end = c["lines"]
        title = f" TITLE {c['title']}" if c["title"] else ""
        terms = " ".join(f"{case} {factor:g}" for case, factor in c["terms"].items())
        lines[start:end] = [f"LOAD {c['number']} LOADTYPE None{title}", "REPEAT LOAD", terms]
    return _join(lines), [c["number"] for c in combos]


# --------------------------------------------------------------------------- steel design
#: Steel design codes, as (code line, yield-stress parameter name). Checked on STAAD.Pro
#: 2025: EN 1993-1-1 takes the design strength as PY (FYLD is an input error there and the
#: GUI drops it), AISC takes FYLD, BS 5950 takes PY.
STEEL_CODES: dict[str, tuple[str, str]] = {
    "AISC 360-16": ("CODE AISC UNIFIED 2016", "FYLD"),
    "AISC 360-10": ("CODE AISC UNIFIED 2010", "FYLD"),
    "EN 1993-1-1": ("CODE EN 1993-1-1:2005", "PY"),
    "BS 5950": ("CODE BS5950", "PY"),
}
_CODE_ALIASES = {
    "aisc360-16": "AISC 360-16", "aisc 360-16": "AISC 360-16", "aisc": "AISC 360-16",
    "aisc unified 2016": "AISC 360-16", "aisc360": "AISC 360-16",
    "aisc360-10": "AISC 360-10", "aisc 360-10": "AISC 360-10", "aisc unified 2010": "AISC 360-10",
    "ec3": "EN 1993-1-1", "eurocode 3": "EN 1993-1-1", "en1993": "EN 1993-1-1",
    "en 1993-1-1": "EN 1993-1-1", "en 1993-1-1:2005": "EN 1993-1-1", "en1993-1-1": "EN 1993-1-1",
    "bs5950": "BS 5950", "bs 5950": "BS 5950",
}

#: What each parameter's value is (stress and length values are written in the units of
#: the call).
STEEL_PARAMETERS: dict[str, str] = {
    "FYLD": "stress", "FU": "stress", "PY": "stress",
    "LY": "length", "LZ": "length", "UNL": "length", "UNT": "length", "UNB": "length",
    "KY": "factor", "KZ": "factor", "CB": "factor", "RATIO": "factor", "MAIN": "factor",
    "NSF": "factor", "DFF": "factor", "CMY": "factor", "CMZ": "factor", "C1": "factor",
    "TRACK": "integer", "BEAM": "integer", "DJ1": "integer", "DJ2": "integer",
    "STP": "integer",
}

#: Parameters accepted per code. A parameter STAAD.Pro does not know for the code is an
#: input-file error, and STAAD.Pro then stops the reload with a dialog that silent mode
#: does not suppress, so each code only takes its own documented parameters.
CODE_PARAMETERS: dict[str, frozenset[str]] = {
    "AISC 360-16": frozenset("FYLD FU KY KZ LY LZ UNT UNB CB RATIO MAIN NSF DFF CMY CMZ TRACK "
                             "BEAM DJ1 DJ2 STP".split()),
    "AISC 360-10": frozenset("FYLD FU KY KZ LY LZ UNT UNB CB RATIO MAIN NSF DFF CMY CMZ TRACK "
                             "BEAM DJ1 DJ2 STP".split()),
    "EN 1993-1-1": frozenset("PY KY KZ LY LZ C1 RATIO MAIN NSF DFF TRACK BEAM DJ1 DJ2".split()),
    "BS 5950": frozenset("PY KY KZ LY LZ UNL RATIO MAIN NSF DFF TRACK BEAM DJ1 DJ2".split()),
}


#: The code used when a call names none and the model has no design block yet.
DEFAULT_STEEL_CODE = "AISC 360-16"


def code_from_line(line: str) -> str | None:
    """The canonical code name for a CODE line of an input file, or None if not supported."""
    key = re.sub(r"\s+", "", line).upper()
    return next((c for c, (code_line, _) in STEEL_CODES.items()
                 if re.sub(r"\s+", "", code_line).upper() == key), None)


def steel_code(name: str) -> str:
    key = re.sub(r"\s+", " ", str(name).strip()).lower()
    canonical = _CODE_ALIASES.get(key) or next(
        (c for c in STEEL_CODES if c.lower() == key), None)
    if canonical is None:
        raise StdEditError(f"Unsupported steel design code '{name}'.")
    return canonical


def compact_ids(ids: Iterable[int]) -> str:
    values = sorted(set(int(i) for i in ids))
    parts: list[str] = []
    i = 0
    while i < len(values):
        j = i
        while j + 1 < len(values) and values[j + 1] == values[j] + 1:
            j += 1
        parts.append(f"{values[i]} TO {values[j]}" if j - i >= 2 else
                     " ".join(str(v) for v in values[i:j + 1]))
        i = j + 1
    return " ".join(parts)


def _target(members: Sequence[int] | None) -> str:
    return "ALL" if not members else "MEMB " + compact_ids(members)


def _wrap(statement: str, width: int = 72) -> list[str]:
    """Split a long statement into STAAD continuation lines (ending in '-')."""
    words = statement.split()
    lines, current = [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current + " -")
            current = word
        else:
            current = f"{current} {word}" if current else word
    lines.append(current)
    return lines


_COMMANDS = {"check_code": "CHECK CODE", "select": "SELECT", "select_optimized": "SELECT OPTIMIZED"}


def design_block(code: str, units: str | None, assignments: Sequence[dict], command: str,
                 command_members: Sequence[int] | None, command_target: str | None = None
                 ) -> list[str]:
    """The lines of one PARAMETER block.

    ``assignments`` are {"parameter": "FYLD", "value": 275000, "members": [..] or None}, or
    {"parameter", "value_text", "target"} for a line carried over verbatim from the file.
    ``units`` None writes no UNIT line (values are then in the units active in the file).
    """
    canonical = steel_code(code)
    out = []
    if units is not None:
        unit = UNIT_COMMANDS.get(units)
        if unit is None:
            raise StdEditError(f"Unknown unit preset '{units}'.")
        out.append(unit)
    code_line, _ = STEEL_CODES[canonical]
    out += ["PARAMETER 1", code_line]
    for item in assignments:
        name = str(item["parameter"]).upper()
        kind = STEEL_PARAMETERS.get(name)
        if kind is None or name not in CODE_PARAMETERS[canonical]:
            raise StdEditError(f"Design parameter '{name}' is not on the allowlist for "
                               f"{canonical}: {' '.join(sorted(CODE_PARAMETERS[canonical]))}.")
        if "value_text" in item:
            out += _wrap(f"{name} {item['value_text']} {item['target']}")
            continue
        value = float(item["value"])
        text = f"{int(round(value))}" if kind == "integer" else f"{value:.6g}"
        out += _wrap(f"{name} {text} {_target(item.get('members'))}")
    cmd = _COMMANDS.get(command)
    if cmd is None:
        raise StdEditError("command must be check_code, select or select_optimized.")
    out += _wrap(f"{cmd} {command_target or _target(command_members)}")
    return out


_UNIT_LENGTH = {"METER": 1.0, "METRE": 1.0, "M": 1.0, "MMS": 0.001, "MM": 0.001, "CM": 0.01,
                "DME": 0.1, "KM": 1000.0, "FEET": 0.3048, "FT": 0.3048, "FEE": 0.3048,
                "INCHES": 0.0254, "INCH": 0.0254, "IN": 0.0254, "INC": 0.0254}
_UNIT_FORCE = {"KN": 1.0, "KNS": 1.0, "MTON": 9.80665, "KIP": 4.4482216, "KIPS": 4.4482216,
               "NEWTON": 0.001, "NEW": 0.001, "N": 0.001, "KG": 0.00980665, "KGS": 0.00980665,
               "POUND": 0.0044482216, "LB": 0.0044482216, "LBS": 0.0044482216,
               "DECANEWTON": 0.01, "DAN": 0.01}


def unit_factors(unit_line: str) -> tuple[float, float] | None:
    """(m per length unit, kN per force unit) of a UNIT command, or None if not understood."""
    words = unit_line.upper().replace("UNIT", " ", 1).split()
    length = next((_UNIT_LENGTH[w] for w in words if w in _UNIT_LENGTH), None)
    force = next((_UNIT_FORCE[w] for w in words if w in _UNIT_FORCE), None)
    return (length, force) if length and force else None


def active_unit_before(text: str, index: int) -> str | None:
    """The last UNIT command at or before line ``index`` (None if the file has none)."""
    lines = _lines(text)
    for i in range(min(index, len(lines) - 1), -1, -1):
        if _UNIT.match(lines[i]):
            return lines[i].strip()
    return None


def read_design_block(text: str) -> dict | None:
    """The last PARAMETER block after the analysis command: code, unit line in force,
    parameter lines (name, value text, target text) and the CHECK CODE / SELECT command."""
    lay = layout(text)
    if not lay.analysis:
        return None
    blocks = [b for b in design_blocks(text) if b[0] > lay.analysis[-1]]
    if not blocks:
        return None
    start, end = blocks[-1]
    lines = lay.lines
    info: dict = {"code": None, "code_line": None, "parameters": [], "command": None,
                  "command_target": None, "start": start, "end": end}
    i = start
    while i < end:
        stmt, last = _logical(lines, i)
        words = stmt.split()
        i = last + 1
        if not words:
            continue
        head = words[0].upper()
        if head == "UNIT" or head.startswith("PARAM"):
            continue
        if head == "CODE":
            info["code_line"] = " ".join(words)
            info["code"] = code_from_line(info["code_line"])
        elif _DESIGN_END.match(stmt):
            upper = " ".join(words).upper()
            for key, cmd in sorted(_COMMANDS.items(), key=lambda kv: -len(kv[1])):
                if upper.startswith(cmd):
                    info["command"] = key
                    info["command_target"] = " ".join(words[len(cmd.split()):]) or "ALL"
                    break
        elif len(words) >= 3:
            info["parameters"].append({"parameter": head, "value_text": words[1],
                                       "target": " ".join(words[2:])})
    param_line = next(k for k in range(start, end) if _PARAMETER.match(lines[k]))
    info["unit_line"] = active_unit_before(text, param_line)
    return info


def carry_parameters(parameters: Sequence[dict], old_code: str | None, new_code: str
                     ) -> tuple[list[dict], list[dict], list[str]]:
    """Parameter lines of one code carried to another: (kept, renamed, dropped names).

    The yield-stress parameter is renamed (FYLD <-> PY, same value); any other parameter the
    new code does not take is dropped, never guessed into another one."""
    new_yield = STEEL_CODES[new_code][1]
    yields = {y for _, y in STEEL_CODES.values()}
    kept, renamed, dropped = [], [], []
    for item in parameters:
        name = item["parameter"].upper()
        if name in yields and name != new_yield:
            renamed.append({**item, "parameter": new_yield, "renamed_from": name})
        elif name in CODE_PARAMETERS[new_code]:
            kept.append(dict(item))
        else:
            dropped.append(name)
    return kept, renamed, sorted(set(dropped))


def design_blocks(text: str) -> list[tuple[int, int]]:
    """(start, end) line ranges of PARAMETER ... CHECK CODE/SELECT blocks, each including a
    UNIT line right before it."""
    lines = _lines(text)
    out = []
    i = 0
    while i < len(lines):
        if _PARAMETER.match(lines[i]):
            start = i
            while start > 0 and _UNIT.match(lines[start - 1]):
                start -= 1
            j = i + 1
            while j < len(lines) and not _DESIGN_END.match(lines[j]) \
                    and not _FINISH.match(lines[j]) and not _ANALYSIS.match(lines[j]):
                j += 1
            if j < len(lines) and _DESIGN_END.match(lines[j]):
                _, j = _logical(lines, j)
                j += 1
            out.append((start, j))
            i = j
        else:
            i += 1
    return out


def set_design_block(text: str, block: Sequence[str], replace_existing: bool = True
                     ) -> tuple[str, int]:
    """Put ``block`` after the analysis command (before FINISH). Returns (text, number of
    earlier design blocks removed)."""
    lay = layout(text)
    _single_stage(lay)
    if not lay.analysis:
        raise StdEditError("The input file has no analysis command; set the analysis type first.")
    lines = list(lay.lines)
    removed = 0
    if replace_existing:
        for start, end in reversed(design_blocks(text)):
            if start > lay.analysis[0]:
                del lines[start:end]
                removed += 1
    finish = next(i for i, x in enumerate(lines) if _FINISH.match(x))
    lines[finish:finish] = list(block)
    return _join(lines), removed


# --------------------------------------------------------------------------- summary
def describe(text: str) -> dict:
    """What the analysis and design part of the file currently says."""
    lay = layout(text)
    lines = lay.lines
    blocks = []
    for start, end in design_blocks(text):
        body = [x.strip() for x in lines[start:end] if x.strip()]
        code = next((x for x in body if x.upper().startswith("CODE")), None)
        blocks.append({"code": code, "code_name": code_from_line(code) if code else None,
                       "lines": len(body)})
    return {
        "analysis_commands": lay.analysis_commands,
        "multi_stage_commands": sorted(set(x.split()[0].upper() for x in lay.multi_stage)),
        "modal": {"cut_off_modes": next((int(re.findall(r"\d+", x)[0]) for x in lines
                                         if _CUTOFF.match(x) and re.findall(r"\d+", x)), None),
                  "mass_requested": any(_MODAL.match(x) for x in lines)},
        "load_combinations": len(combinations(text)),
        "repeat_loads": sum(1 for x in lines if _REPEAT.match(x)),
        "direct_analysis_definition": read_direct_block(text),
        "design_blocks": blocks,
    }


# --------------------------------------------------------------------------- Phase 5: blocks
#: Top-level commands that start a block in the outline (the first words of a statement).
_HEADS = re.compile(
    r"^\s*(STAAD\b|START\s+\w+|INPUT\s+WIDTH|UNIT\b|JOINT\s+COORD\w*|MEMBER\s+INCI\w*|"
    r"ELEMENT\s+INCI\w*|SOLID\s+INCI\w*|ELEMENT\s+PROP\w*|MEMBER\s+PROP\w*|DEFINE\s+\w+|"
    r"CONSTANTS?\b|SUPPORTS?\b|MEMBER\s+(RELE\w*|TRUSS|TENS\w*|COMP\w*|OFFS\w*|CABLE|"
    r"CRACKED|IGNORE)|ELEMENT\s+(RELE\w*|PLANE|IGNORE)|SPRING\b|CUT\s+OFF|MODAL\s+CAL\w*|"
    r"LOAD\s+COMB\w*\s+\d+|LOAD\s+\d+|LOAD\s+LIST|PERF\w*\b|PDELTA\b|PARAM\w*\b|PRINT\b|"
    r"FINI\w*|CHANGE\b|SET\b|SLAVE\b|FLOOR\s+DIA\w*|GROUP\b|MEMBER\s+ATTR\w*|DRAW\b|"
    r"SECTION\b|LOAD\s+ENVEL\w*|NOTIONAL\b)", re.IGNORECASE)
#: Blocks whose body runs to a matching END line.
_FENCED = {
    "START JOB": re.compile(r"^\s*END\s+JOB\b", re.I),
    "START GROUP": re.compile(r"^\s*END\s+GROUP\b", re.I),
    "START CONCRETE": re.compile(r"^\s*END\s+CONCRETE\b", re.I),
    "START USER": re.compile(r"^\s*END\b", re.I),
    "DEFINE MATERIAL": re.compile(r"^\s*END\s+DEFINE\s+MAT\w*", re.I),
    "DEFINE DIRECT": re.compile(r"^\s*END(\s+DIRECT\b.*)?\s*$", re.I),
    "DEFINE REFERENCE": re.compile(r"^\s*END\s+DEFINE\s+REF\w*", re.I),
    "DEFINE ENVELOPE": re.compile(r"^\s*END\s+DEFINE\s+ENV\w*", re.I),
    "DEFINE PMEMBER": re.compile(r"^\s*END\b", re.I),
}


#: Lines that match _HEADS but belong to the load case they stand in: its UNIT and PRINT lines, and
#: the loading items SUPPORT DISPLACEMENT LOAD and NOTIONAL LOAD.
_CASE_BODY = re.compile(r"^\s*(UNIT\b|PRINT\b|SUPP\w*\s+DISP|NOTIONAL\s+LOAD)", re.IGNORECASE)


def _head_name(statement: str) -> str:
    words = statement.strip().upper().replace(";", " ").split()
    if not words:
        return ""
    if words[0] == "LOAD" and len(words) > 1:
        if words[1].startswith("COMB") and len(words) > 2:
            return f"LOAD COMB {words[2]}"
        if words[1].isdigit():
            return f"LOAD {words[1]}"
        return " ".join(words[:2])
    if words[0].startswith("PARAM") and len(words) > 1:
        return f"PARAMETER {words[1]}"
    if words[0] == "DEFINE":
        # DEFINE UBC LOAD / DEFINE IBC 2018 LOAD / DEFINE WIND LOAD / DEFINE REFERENCE LOADS
        upto = next((i for i, w in enumerate(words) if w.startswith("LOAD")), None)
        return " ".join(words[:upto + 1] if upto is not None and upto < 6 else words[:2])
    if words[0] in ("START", "MEMBER", "ELEMENT", "JOINT", "SOLID", "INPUT", "CUT", "MODAL",
                    "FLOOR"):
        return " ".join(words[:2])
    return words[0]


def blocks(text: str) -> list[dict]:
    """The file as an outline: each top-level block with its name, first line (1-based),
    last line and the lines it covers. Comment lines (*) belong to the block they are in."""
    lines = _lines(text)
    out: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        in_case = bool(out) and out[-1]["name"].startswith("LOAD ")
        if in_case and _CASE_BODY.match(line):
            out[-1]["end"] = i              # a load case keeps its UNIT / PRINT lines and these items
            i += 1
            continue
        if stripped and not stripped.startswith("*") and _HEADS.match(line):
            name = _head_name(stripped)
            end = i
            fence = next((p for k, p in _FENCED.items() if name.startswith(k)), None)
            if fence is not None:
                j = i + 1
                while j < len(lines) and not fence.match(lines[j]):
                    j += 1
                end = min(j, len(lines) - 1)
            else:
                _, end = _logical(lines, i)
            out.append({"name": name, "start": i, "end": end})
            i = end + 1
            continue
        if out:
            out[-1]["end"] = i          # body lines belong to the open block
        i += 1
    # the last block must not swallow trailing blank lines
    for block in out:
        while block["end"] > block["start"] and not lines[block["end"]].strip():
            block["end"] -= 1
    return out


def outline(text: str) -> list[dict]:
    rows = []
    lines = _lines(text)
    for b in blocks(text):
        rows.append({"block": b["name"], "line": b["start"] + 1,
                     "lines": b["end"] - b["start"] + 1, "first": lines[b["start"]].strip()[:80]})
    return rows


def block_lines(text: str, name: str, occurrence: int = 1) -> tuple[int, list[str]]:
    """(first line number, the lines) of the named block; StdEditError if absent."""
    wanted = " ".join(name.strip().upper().split())
    found = [b for b in blocks(text) if b["name"] == wanted]
    if not found:
        raise StdEditError(f"The input file has no block '{name}'.")
    if not 1 <= occurrence <= len(found):
        raise StdEditError(f"Block '{name}' occurs {len(found)} times; occurrence "
                           f"{occurrence} does not exist.")
    b = found[occurrence - 1]
    lines = _lines(text)
    return b["start"] + 1, lines[b["start"]:b["end"] + 1]


#: What apply_std_commands may write. Definitions: DEFINE ... LOAD(S) for environmental and
#: seismic loading, reference loads, time history and envelopes. Load-case items: the loading
#: commands that use those definitions. The concrete design block. Everything else has its own
#: tool or is refused.
_DEF_ALLOWED = re.compile(
    r"^\s*DEFINE\s+(?!MATERIAL|DIRECT|PMEMBER|MESH|PARAMETRIC)"
    r"(\w+\s+){0,4}(LOADS?|LOADING|HISTORY|SPECTRUM)\b|^\s*DEFINE\s+(REFERENCE\s+LOADS?|"
    r"TIME\s+HISTORY|ENVELOPE)\b", re.IGNORECASE)
_ITEM_ALLOWED = re.compile(
    r"^\s*(WIND\s+LOAD|SPECTRUM|NOTIONAL\s+LOAD|REFERENCE\s+LOAD|SNOW\s+LOAD|TIME\s+LOAD|"
    r"GROUND\s+MOTION|FLOOR\s+LOAD|ONEWAY\s+LOAD|\w+\s+LOAD\s+[XYZ]\b)", re.IGNORECASE)
_CONCRETE_START = re.compile(r"^\s*START\s+CONCRETE\s+DESIGN\b", re.IGNORECASE)
_CONCRETE_END = re.compile(r"^\s*END\s+CONCRETE\s+DESIGN\b", re.IGNORECASE)
_NEVER = re.compile(r"^\s*(INCLUDE|FINI\w*|STAAD\b|SET\b|CHANGE\b|LOAD\s+(\d+|COMB|LIST)\b|"
                    r"PERF\w*|PDELTA|JOINT\s+COORD|MEMBER\s+INCI|ELEMENT\s+INCI|UNIT\b|"
                    r"DEFINE\s+(MATERIAL|DIRECT)|START\s+(JOB|GROUP|USER))", re.IGNORECASE)
#: Commands that end a definition or design block and start another part of the input file
#: (geometry, properties, constants, supports, specifications, load cases, analysis, steel
#: design). STAAD.Pro accepts abbreviated command words, so each word is matched by its stem;
#: lines that belong inside the blocks written here (SELFWEIGHT, JOINT WEIGHT, MEMBER WEIGHT,
#: MEMBER LOAD, CHECK SOFT STORY, LOAD R1 ..., DESIGN BEAM ...) do not match.
_TOP_LEVEL = re.compile(
    r"^\s*(STAAD\b|START\b|INPUT\s+WID|UNIT\b|INCLUDE\b|FINI\w*|"
    r"JOI\w*\s+COO|MEM\w*\s+(INC|PROP|REL|TRU|TEN|COM|OFF|CAB|CRA)|"
    r"ELE\w*\s+(INC|PROP|REL|PLA|IGN)|SOL\w*\s+INC|SUR\w*\s+INC|"
    r"CONS\w*\b|SUPP\w*\b|SPRING\b|SLAV\w*\b|DEFI\w*\b|"
    r"LOAD\w*\s+(\d+|COMB\w*|LIST|ENVEL\w*|GENER\w*)\b|REPE\w*\s+LOAD|"
    r"PERF\w*\b|PDEL\w*\b|NONL\w*\b|CHAN\w*\b|SET\b|CUT\s+OFF|MODAL\s+CAL|"
    r"PARAM\w*\b|CHEC\w*\s+CODE|SELE\w*\b|DELE\w*\b|INAC\w*\b)", re.IGNORECASE)
_DATA_LINE = re.compile(r"^\s*[-+0-9.;,\s]+$|^\s*(\w+\s+)?[-+0-9.]", re.IGNORECASE)
MAX_COMMAND_LINES = 500


def _clean(lines: Sequence[str]) -> list[str]:
    out = [x.rstrip() for x in lines if x is not None and str(x).strip()]
    if not out:
        raise StdEditError("No lines were given.")
    if len(out) > MAX_COMMAND_LINES:
        raise StdEditError(f"At most {MAX_COMMAND_LINES} lines per call.")
    for x in out:
        if "\t" in x or any(ord(c) < 32 or ord(c) == 127 for c in x):
            raise StdEditError("Lines may not contain tabs or control characters.")
        if len(x) > 79 and not x.rstrip().endswith("-"):
            raise StdEditError(f"Line longer than 79 characters (STAAD.Pro's INPUT WIDTH): "
                               f"'{x[:40]}...'; continue it with ' -' at the end.")
        if "\\\\" in x and os.environ.get("STAAD_MCP_ALLOW_UNC", "").strip().lower() not in (
                "1", "true", "yes"):
            # a READ / FILE reference to a \\host\share path makes STAAD.Pro sign in to that host when it
            # analyses the model: the same rule as for model paths (staad_bridge._local_path)
            raise StdEditError(f"'{x.strip()[:40]}' names a network path; files these commands "
                               "read must be on this PC (or set STAAD_MCP_ALLOW_UNC=1).")
    return out


def _statements(line: str) -> list[str]:
    """The commands on one line. STAAD.Pro reads ';' as the end of a command, so a check that looks only at the
    start of the line would pass anything written after a ';' (WIND LOAD X 1 TYPE 1 ; INCLUDE ...)."""
    return [part.strip() for part in line.split(";") if part.strip()]


def _refuse_never(lines: Sequence[str]) -> None:
    bad = [part for x in lines for part in _statements(x) if _NEVER.match(part)]
    if bad:
        raise StdEditError(f"These commands are not written by apply_std_commands: {bad[:5]}. "
                           "Geometry, load cases, units, analysis commands, FINISH and INCLUDE "
                           "have their own tools or are refused.")


def _refuse_top_level(lines: Sequence[str], inside: str) -> None:
    """Refuse lines that would end the block being written and start another part of the file.
    A denylist of single commands cannot do this: anything after such a line is read by
    STAAD.Pro as that other part (MEMBER PROPERTY, CONSTANTS, SUPPORTS ...), and the entity
    counts checked after the reload do not change."""
    bad = [part for x in lines for part in _statements(x) if _TOP_LEVEL.match(part)]
    if bad:
        raise StdEditError(f"These lines do not belong inside {inside}: {bad[:5]}. They start "
                           "another part of the input file (geometry, properties, constants, "
                           "supports, load cases, analysis, steel design), which has its own "
                           "tool; apply_std_commands writes the block it names and nothing else.")


def _wrap_units(lines: list[str], insert_at: int, unit_command: str | None,
                body: list[str]) -> list[str]:
    """Wrap `body` in unit_command and a line restoring the units in force at insert_at."""
    if not unit_command:
        return body
    current = active_unit_before(_join(lines), insert_at - 1)
    if current is None:
        # Nothing to restore to: the UNIT line would stay in force for every load after it.
        raise StdEditError("The input file sets no UNIT before this point, so the units in "
                           "force cannot be restored after the new lines. Add a UNIT line near "
                           "the top of the file in STAAD.Pro, or give no `units` and write the "
                           "values in STAAD.Pro's default units for this model.")
    if unit_factors(current) is None:
        raise StdEditError(f"The UNIT line in force there ('{current}') does not name both a "
                           "length and a force unit, so the units cannot be restored safely.")
    if unit_factors(current) == unit_factors(unit_command):
        return body
    return [unit_command] + body + [current]


def _first_primary_load(lines: Sequence[str]) -> int | None:
    for i, line in enumerate(lines):
        m = _LOAD_HEAD.match(line)
        if m and not _COMB_HEAD.match(line):
            return i
    return None


def add_definition(text: str, new: Sequence[str], unit_command: str | None,
                   replace: bool = False) -> tuple[str, dict]:
    """Put one DEFINE ... block before the first primary load case. A block of the same name
    is refused unless replace (then it is replaced in place)."""
    body = _clean(new)
    if not _DEF_ALLOWED.match(body[0]):
        raise StdEditError(f"'{body[0].strip()}' is not a definition apply_std_commands writes "
                           "(DEFINE <wind / seismic / snow> LOAD, DEFINE REFERENCE LOADS, "
                           "DEFINE TIME HISTORY, DEFINE ENVELOPE).")
    after_head = _statements(body[0])[1:]       # commands written behind the DEFINE line with ';'
    _refuse_never(after_head + body[1:])
    if any(_DEF_ALLOWED.match(part) for x in after_head + body[1:] for part in _statements(x)):
        raise StdEditError("Give one DEFINE block per call.")
    _refuse_top_level(after_head + body[1:], _head_name(body[0]))
    name = _head_name(body[0])
    lines = _lines(text)
    existing = [b for b in blocks(text) if b["name"] == name]
    info: dict = {"block": name, "replaced": None}
    if existing:
        if not replace:
            raise StdEditError(f"The input file already has '{name}' (line "
                               f"{existing[0]['start'] + 1}); set replace to change it.")
        b = existing[0]
        info["replaced"] = [x.strip() for x in lines[b["start"]:b["end"] + 1]]
        insert_at = b["start"]
        del lines[b["start"]:b["end"] + 1]
    else:
        if replace:
            raise StdEditError(f"The input file has no '{name}' to replace.")
        insert_at = _first_primary_load(lines)
        if insert_at is None:
            raise StdEditError("The input file has no primary load case; definitions go "
                               "before the first LOAD n.")
    lines[insert_at:insert_at] = _wrap_units(lines, insert_at, unit_command, body)
    info["written"] = body
    return _join(lines), info


def _load_case_span(lines: Sequence[str], case: int) -> tuple[int, int]:
    start = next((i for i, x in enumerate(lines)
                  if (m := _LOAD_HEAD.match(x)) and not _COMB_HEAD.match(x)
                  and int(m.group(1)) == int(case)), None)
    if start is None:
        raise StdEditError(f"The input file has no primary load case {case}.")
    end = start + 1
    while end < len(lines):
        if _HEADS.match(lines[end]) and not _CASE_BODY.match(lines[end]):
            break
        end += 1
    while end - 1 > start and not lines[end - 1].strip():
        end -= 1
    return start, end


def add_to_load_case(text: str, case: int, new: Sequence[str],
                     unit_command: str | None) -> tuple[str, dict]:
    """Append loading items (WIND LOAD, SPECTRUM, <code> LOAD X, NOTIONAL LOAD, ...) with their
    data lines at the end of primary load case `case`."""
    body = _clean(new)
    if not _ITEM_ALLOWED.match(body[0]):
        raise StdEditError(f"'{body[0].strip()}' is not a load item apply_std_commands writes "
                           "(WIND LOAD, SPECTRUM, <code> LOAD X/Y/Z, NOTIONAL LOAD, REFERENCE "
                           "LOAD, SNOW LOAD, TIME LOAD, GROUND MOTION, FLOOR LOAD, ONEWAY LOAD).")
    _refuse_never(body)
    for part in [part for x in body for part in _statements(x)][1:]:
        if not (_ITEM_ALLOWED.match(part) or _DATA_LINE.match(part)):
            raise StdEditError(f"'{part}' is neither a load item nor its data.")
    lines = _lines(text)
    start, end = _load_case_span(lines, case)
    lines[end:end] = _wrap_units(lines, end, unit_command, body)
    return _join(lines), {"load_case": int(case), "written": body,
                          "load_case_header": lines[start].strip()}


def set_concrete_design(text: str, new: Sequence[str] | None, unit_command: str | None
                        ) -> tuple[str, dict]:
    """Write (or with new=None remove) the START CONCRETE DESIGN ... END CONCRETE DESIGN block,
    after the analysis command and the steel design, before FINISH; an existing one is
    replaced."""
    lines = _lines(text)
    found = [b for b in blocks(text) if b["name"] == "START CONCRETE"]
    old = None
    if found:
        b = found[0]
        old = [x.strip() for x in lines[b["start"]:b["end"] + 1]]
        del lines[b["start"]:b["end"] + 1]
    info: dict = {"block": "START CONCRETE DESIGN", "replaced": old}
    if new is None:
        if old is None:
            raise StdEditError("The input file has no concrete design block to remove.")
        return _join(lines), info
    body = _clean(new)
    if not _CONCRETE_START.match(body[0]) or not _CONCRETE_END.match(body[-1]):
        raise StdEditError("A concrete design block starts with START CONCRETE DESIGN and ends "
                           "with END CONCRETE DESIGN.")
    if len(_statements(body[0])) != 1 or len(_statements(body[-1])) != 1:
        raise StdEditError("The START CONCRETE DESIGN and END CONCRETE DESIGN lines take no other "
                           "command after a ';'.")
    _refuse_never(body[1:-1])
    _refuse_top_level(body[1:-1], "the concrete design block")
    lay = layout(_join(lines))
    if lay.finish is None or not lay.analysis:
        raise StdEditError("The input file needs an analysis command and FINISH; the concrete "
                           "design block goes between them.")
    lines = lay.lines
    lines[lay.finish:lay.finish] = _wrap_units(lines, lay.finish, unit_command, body)
    info["written"] = body
    return _join(lines), info


def remove_block(text: str, name: str, occurrence: int = 1) -> tuple[str, dict]:
    """Remove one definition block apply_std_commands may write (DEFINE ... LOAD etc.)."""
    lines = _lines(text)
    wanted = " ".join(name.strip().upper().split())
    if wanted.startswith("START CONCRETE"):
        return set_concrete_design(text, None, None)
    if not _DEF_ALLOWED.match(wanted):
        raise StdEditError(f"apply_std_commands removes only the definitions it writes "
                           f"(DEFINE ... LOAD, REFERENCE LOADS, TIME HISTORY, ENVELOPE) and the "
                           f"concrete design block, not '{name}'.")
    found = [b for b in blocks(text) if b["name"] == wanted]
    if not found or not 1 <= occurrence <= len(found):
        raise StdEditError(f"The input file has no block '{name}'.")
    b = found[occurrence - 1]
    removed = [x.strip() for x in lines[b["start"]:b["end"] + 1]]
    del lines[b["start"]:b["end"] + 1]
    return _join(lines), {"block": wanted, "removed": removed}


def lines_kept(saved: str, written: Sequence[str]) -> list[str]:
    """The written lines that are missing from the saved file (compared without spacing or
    case); STAAD.Pro may reformat numbers, so numeric tokens are compared as numbers."""
    def norm(x: str) -> tuple:
        out = []
        for token in x.upper().replace(";", " ; ").split():
            try:
                out.append(round(float(token), 9))
            except ValueError:
                out.append(token)
        return tuple(out)
    have = {norm(x) for x in _lines(saved) if x.strip()}
    return [x.strip() for x in written if norm(x) not in have]
