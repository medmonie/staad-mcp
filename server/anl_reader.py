"""
anl_reader.py - read steel design and buckling results from a STAAD.Pro .ANL output file.

STAAD.Pro 2025's OpenSTAAD gives the governing steel design ratio per member
(Output.GetMemberSteelDesignRatio) but not the clause, the load case or the forces, and it
gives no buckling factors. Those are read here from the output file, which is what an
engineer would check by hand. Pure text functions, tested offline against real output.

Two design report layouts exist in 2025:
* the boxed report of the newer codes (AISC 360-16 and others):
      |  Member No:        1       Profile:  ST  HE200B   ...
      |  Status:        PASS       Ratio:         0.039       Loadcase:      102    |
      |  Location:      0.00       Ref:      Cl.E3                                  |
      |  Pz:       52.38     C     Vy:       0.9099E-01       Vx:      0.000        |
      |  Tz:       0.000           My:        0.000           Mx:     0.3640        |
* the classic table (EN 1993-1-1, BS 5950 and most older codes):
       MEMBER     TABLE       RESULT/   CRITICAL COND/     RATIO/     LOADING/
                                FX            MY             MZ       LOCATION
       *     4 ST  IPE300       FAIL     BS-4.3.6           1.201       102
                                 0.09 T          0.00          74.24        0.00
  (EN 1993-1-1 puts the PASS/FAIL part on the line after the section name).
"""

from __future__ import annotations

import re
from typing import Any

_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[EeDd][-+]?\d+)?"

_FORCE_TO_KN = {"KN": 1.0, "KIP": 4.4482216, "MTON": 9.80665, "NEWT": 0.001, "KG": 0.00980665,
                "POUN": 0.0044482216, "DECA": 0.01, "KNS": 1.0}
_LENGTH_TO_M = {"METE": 1.0, "MMS": 0.001, "CM": 0.01, "FEET": 0.3048, "INCH": 0.0254,
                "DME": 0.1, "KM": 1000.0}


def _f(text: str) -> float:
    return float(text.replace("D", "E").replace("d", "e"))


def _units(line: str) -> tuple[str, str] | None:
    mo = re.search(r"ALL UNITS ARE\s*-\s*(\w+)\s+(\w+)", line, re.IGNORECASE)
    return (mo.group(1).upper(), mo.group(2).upper()) if mo else None


def _code_title(line: str) -> str | None:
    mo = re.search(r"CODE CHECKING\s*-\s*(.+?)\s*$", line, re.IGNORECASE)
    if mo:
        title = re.sub(r"\s+", " ", mo.group(1).strip(" *")).strip()
        if title.startswith("(") and title.endswith(")") and title.count("(") == 1:
            title = title[1:-1].strip()
        return title or None
    return None


_BOX_MEMBER = re.compile(r"Member No:\s*(\d+)\s+Profile:\s*(\S+)\s+(\S+)", re.IGNORECASE)
_BOX_STATUS = re.compile(rf"Status:\s*(PASS|FAIL)\s+Ratio:\s*({_NUM})\s+Loadcase:\s*(\d+)",
                         re.IGNORECASE)
_BOX_LOC = re.compile(rf"Location:\s*({_NUM})\s+Ref:\s*(.*?)\s*\|", re.IGNORECASE)
_BOX_P = re.compile(rf"Pz:\s*({_NUM})\s*([CT])?\s+Vy:\s*({_NUM})\s+Vx:\s*({_NUM})", re.IGNORECASE)
_BOX_T = re.compile(rf"Tz:\s*({_NUM})\s+My:\s*({_NUM})\s+Mx:\s*({_NUM})", re.IGNORECASE)

_TABLE_HEAD = re.compile(r"MEMBER\s+TABLE\s+RESULT/", re.IGNORECASE)
_TABLE_END = re.compile(r"END OF TABULATED RESULT", re.IGNORECASE)
_TABLE_MEMBER = re.compile(r"^\s*(\*)?\s*(\d+)\s+([A-Z]{1,4})\s+(\S+)(.*)$")
_TABLE_RESULT = re.compile(rf"\b(PASS|FAIL)\s+(.+?)\s+({_NUM})\s+(\d+)\s*$")
_TABLE_FORCES = re.compile(rf"^\s*({_NUM})\s*([CT])?\s+({_NUM})\s+({_NUM})\s+({_NUM})\s*$")


def parse_steel_design(text: str) -> dict[str, Any]:
    """Every member's governing design result in the output (the last report wins).

    Returns {"codes": [...], "units": (force, length) of the report, "members": {id: row}}.
    Forces are in the report's units; FX is negative in compression (STAAD convention
    is to print the magnitude with C or T)."""
    lines = text.replace("\r\n", "\n").split("\n")
    members: dict[int, dict[str, Any]] = {}
    codes: list[str] = []
    units: tuple[str, str] | None = None
    in_table = False
    pending: dict[str, Any] | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        title = _code_title(line)
        if title and title not in codes:
            codes.append(title)
        found_units = _units(line)
        if found_units:
            units = found_units
        code = codes[-1] if codes else None

        # ---- boxed layout
        mo = _BOX_MEMBER.search(line)
        if mo:
            row: dict[str, Any] = {"member": int(mo.group(1)),
                                   "profile": f"{mo.group(2)} {mo.group(3)}".strip(),
                                   "code": code}
            for j in range(i + 1, min(i + 6, len(lines))):
                text_j = lines[j]
                if (m2 := _BOX_STATUS.search(text_j)):
                    row.update(status=m2.group(1).upper(), ratio=_f(m2.group(2)),
                               load_case=int(m2.group(3)))
                elif (m2 := _BOX_LOC.search(text_j)):
                    row.update(location=_f(m2.group(1)), clause=m2.group(2).strip())
                elif (m2 := _BOX_P.search(text_j)):
                    fx = _f(m2.group(1))
                    row.update(FX=-abs(fx) if (m2.group(2) or "").upper() == "C" else abs(fx),
                               FY=_f(m2.group(3)), FZ=_f(m2.group(4)))
                elif (m2 := _BOX_T.search(text_j)):
                    row.update(MX=_f(m2.group(1)), MY=_f(m2.group(2)), MZ=_f(m2.group(3)))
            if "ratio" in row:
                row["units"] = units
                members[row["member"]] = row
            i += 1
            continue

        # ---- classic table layout
        if _TABLE_HEAD.search(line):
            in_table = True
            i += 1
            continue
        if _TABLE_END.search(line):
            in_table = False
            i += 1
            continue
        if in_table:
            mo = _TABLE_MEMBER.match(line)
            if mo:
                pending = {"member": int(mo.group(2)), "profile": f"{mo.group(3)} {mo.group(4)}",
                           "code": code, "flagged": bool(mo.group(1))}
                rest = mo.group(5)
                res = _TABLE_RESULT.search(rest)
                if not res and i + 1 < len(lines):
                    res = _TABLE_RESULT.search(lines[i + 1])
                    if res:
                        i += 1
                if res:
                    pending.update(status=res.group(1).upper(),
                                   clause=re.sub(r"\s+", " ", res.group(2).strip()),
                                   ratio=_f(res.group(3)), load_case=int(res.group(4)))
                    if i + 1 < len(lines) and (fo := _TABLE_FORCES.match(lines[i + 1])):
                        fx = _f(fo.group(1))
                        pending.update(FX=-abs(fx) if (fo.group(2) or "") == "C" else abs(fx),
                                       MY=_f(fo.group(3)), MZ=_f(fo.group(4)),
                                       location=_f(fo.group(5)))
                        i += 1
                    pending["units"] = units
                    members[pending["member"]] = pending
                pending = None
        i += 1
    return {"codes": codes, "units": units, "members": members}


def design_unit_factors(units: tuple[str, str] | None) -> tuple[float, float] | None:
    """(kN per report force unit, m per report length unit), or None if not recognised."""
    if not units:
        return None
    force = next((v for k, v in _FORCE_TO_KN.items() if units[0].startswith(k)), None)
    length = next((v for k, v in _LENGTH_TO_M.items() if units[1].startswith(k)), None)
    return (force, length) if force and length else None


_BUCKLING_CASE = re.compile(r"BUCKLING ITERATIONS FOR CASE NO\.\s*(\d+)", re.IGNORECASE)
_BUCKLING_ROW = re.compile(rf"^\s*(\d+)\s+({_NUM})\s+({_NUM})\s+({_NUM})\s*$")


def parse_buckling(text: str) -> list[dict[str, Any]]:
    """Buckling factor per load case from STAAD's iterative buckling analysis.

    The factor is the last iterate; ``lower_bound`` and ``upper_bound`` bracket the true
    value (the solver bisects between them)."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in lines:
        mo = _BUCKLING_CASE.search(line)
        if mo:
            current = {"load_case": int(mo.group(1)), "iterations": 0, "converged": False,
                       "buckling_factor": None, "lower_bound": None, "upper_bound": None,
                       "warning": None}
            out.append(current)
            continue
        if current is None:
            continue
        row = _BUCKLING_ROW.match(line)
        if row:
            current["iterations"] = int(row.group(1))
            current["buckling_factor"] = _f(row.group(2))
            upper, lower = _f(row.group(3)), _f(row.group(4))
            current["upper_bound"] = upper if 0 < upper < 1e9 else None
            current["lower_bound"] = lower if lower > 0 else None
        elif "CONVERGED" in line.upper() and "WITHOUT" not in line.upper():
            current["converged"] = True
            current = None
        elif "WARNING" in line.upper():
            current["warning"] = line.strip(" *")
            current = None
    return out


def analysis_errors(text: str, limit: int = 10) -> list[str]:
    """'**** ERROR' lines of the output, e.g. a missing licence for an analysis option."""
    found = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if re.search(r"\*{2,}\s*ERROR", line, re.IGNORECASE):
            clean = line.strip(" *")
            if clean and clean not in found:
                found.append(clean)
                if len(found) >= limit:
                    break
    return found
