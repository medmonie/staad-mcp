"""Offline tests of the .std text edits used by Phase 4 (std_file.py)."""
from __future__ import annotations

import pytest

import std_file as sf

FRAME = """STAAD SPACE
UNIT METER KN
JOINT COORDINATES
1 0 0 0; 2 0 4 0;
MEMBER INCIDENCES
1 1 2;
SUPPORTS
1 FIXED
LOAD 1 LOADTYPE Dead  TITLE DEAD
SELFWEIGHT Y -1
LOAD 2 LOADTYPE Live  TITLE LIVE
JOINT LOAD
2 FX 10
LOAD COMB 101 1.4D
1 1.4
LOAD COMB 102 1.2D+1.6L
1 1.2 2 1.6
PERFORM ANALYSIS
FINISH
"""


def test_layout_finds_analysis_and_finish():
    lay = sf.layout(FRAME)
    assert lay.analysis_commands == ["PERFORM ANALYSIS"]
    assert lay.lines[lay.finish] == "FINISH"


def test_set_analysis_replaces_single_command():
    text, old = sf.set_analysis(FRAME, sf.analysis_command("pdelta", iterations=20))
    assert old == "PERFORM ANALYSIS"
    assert "PDELTA 20 ANALYSIS SMALLDELTA" in text and "PERFORM ANALYSIS" not in text
    text, old = sf.set_analysis(text, sf.analysis_command("linear"))
    assert old.startswith("PDELTA") and "PERFORM ANALYSIS" in text


def test_analysis_commands():
    assert sf.analysis_command("pdelta", 5, "large") == "PDELTA 5 ANALYSIS LARGEDELTA"
    assert sf.analysis_command("pdelta", 0, geometric_stiffness=True) == "PDELTA KG ANALYSIS"
    assert sf.analysis_command("buckling", buckling_steps=4) == "PERFORM BUCKLING ANALYSIS MAXSTEP 4"
    with pytest.raises(sf.StdEditError):
        sf.analysis_command("dynamic")


def test_set_analysis_adds_when_missing():
    text = FRAME.replace("PERFORM ANALYSIS\n", "")
    out, old = sf.set_analysis(text, "PERFORM ANALYSIS")
    assert old is None
    assert out.splitlines()[-2:] == ["PERFORM ANALYSIS", "FINISH"]


def test_multi_stage_refused():
    with pytest.raises(sf.StdEditError, match="multi-stage"):
        sf.set_analysis(FRAME.replace("FINISH", "CHANGE\nPERFORM ANALYSIS\nFINISH"), "PERFORM ANALYSIS")
    with pytest.raises(sf.StdEditError, match="2 analysis commands"):
        sf.set_analysis(FRAME.replace("FINISH", "PERFORM ANALYSIS\nFINISH"), "PERFORM ANALYSIS")


def test_combinations_read_and_convert():
    combos = sf.combinations(FRAME)
    assert [c["number"] for c in combos] == [101, 102]
    assert combos[1]["terms"] == {1: 1.2, 2: 1.6}
    text, done = sf.combinations_to_repeat_loads(FRAME)
    assert done == [101, 102]
    assert "LOAD COMB" not in text
    assert "LOAD 102 LOADTYPE None TITLE 1.2D+1.6L\nREPEAT LOAD\n1 1.2 2 1.6" in text


def test_srss_and_nested_combinations_refused():
    with pytest.raises(sf.StdEditError, match="SRSS"):
        sf.combinations_to_repeat_loads(FRAME.replace("LOAD COMB 101 1.4D", "LOAD COMB 101 SRSS"))
    with pytest.raises(sf.StdEditError, match="other combinations"):
        sf.combinations_to_repeat_loads(FRAME.replace("1 1.2 2 1.6", "101 1.0 2 1.6"))


def test_modal_settings():
    text = sf.set_modal(FRAME, 1, 6)
    lines = text.splitlines()
    assert lines.index("CUT OFF MODE SHAPE 6") < lines.index("LOAD 1 LOADTYPE Dead  TITLE DEAD")
    assert lines[lines.index("MODAL CALCULATION REQUESTED") - 1] == "SELFWEIGHT Y -1"
    again = sf.set_modal(text, 2, 3)
    assert again.count("MODAL CALCULATION REQUESTED") == 1 and "CUT OFF MODE SHAPE 3" in again
    assert "CUT OFF" not in sf.set_modal(again, None, 0)
    with pytest.raises(sf.StdEditError):
        sf.set_modal(FRAME, 9, 4)


def test_design_block_and_replacement():
    block = sf.design_block("AISC 360-16", "kN_m", [
        {"parameter": "FYLD", "value": 275000, "members": None},
        {"parameter": "TRACK", "value": 2, "members": [1, 2, 3, 5]},
    ], "check_code", None)
    assert block == ["UNIT METER KN", "PARAMETER 1", "CODE AISC UNIFIED 2016",
                     "FYLD 275000 ALL", "TRACK 2 MEMB 1 TO 3 5", "CHECK CODE ALL"]
    text, removed = sf.set_design_block(FRAME, block)
    assert removed == 0 and text.splitlines()[-2:] == ["CHECK CODE ALL", "FINISH"]
    ec3 = sf.design_block("EC3", "kN_m", [{"parameter": "PY", "value": 355000}], "check_code", [1])
    text2, removed = sf.set_design_block(text, ec3)
    assert removed == 1 and "AISC" not in text2 and "CODE EN 1993-1-1:2005" in text2
    assert text2.count("PARAMETER 1") == 1
    info = sf.describe(text2)
    assert info["design_blocks"][0]["code"] == "CODE EN 1993-1-1:2005"


def test_design_block_refusals():
    with pytest.raises(sf.StdEditError, match="allowlist"):
        sf.design_block("AISC", "kN_m", [{"parameter": "XYZ", "value": 1}], "check_code", None)
    with pytest.raises(sf.StdEditError, match="Unsupported"):
        sf.design_block("ACI 318", "kN_m", [], "check_code", None)
    with pytest.raises(sf.StdEditError, match="no analysis command"):
        sf.set_design_block(FRAME.replace("PERFORM ANALYSIS\n", ""), ["CHECK CODE ALL"])


def test_long_member_lists_wrap():
    block = sf.design_block("AISC", "kN_m", [{"parameter": "KY", "value": 1.0,
                                             "members": list(range(1, 200, 2))}],
                            "check_code", None)
    ky = [x for x in block if x.startswith("KY") or not x[0].isalpha()]
    assert len(ky) > 1 and all(len(x) <= 79 for x in block)
    assert all(x.endswith("-") for x in ky[:-1])
