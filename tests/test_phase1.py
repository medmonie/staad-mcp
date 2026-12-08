"""
Offline tests for roadmap Phase 1 (build a stable frame from scratch), run
through the MCP tool functions against the simulated OpenSTAAD.
"""

import asyncio
import os

import pytest

import tools_impl as server
from fake_openstaad import FakeMarshal, FakeStaad, write_std
from staad_bridge import STAADBridge


def run(tool, **kwargs):
    return asyncio.run(tool(**kwargs))


@pytest.fixture(autouse=True)
def short_analysis_grace(monkeypatch):
    monkeypatch.setenv("STAAD_MCP_ANALYSIS_START_GRACE", "0.5")


@pytest.fixture
def env(tmp_path):
    path = write_std(str(tmp_path / "frame.std"))
    app = FakeStaad(path)
    app.results_available = False                # an edited model, ready for changes
    bridge = STAADBridge(lambda: FakeMarshal(app))
    server.set_bridge(bridge)
    yield app, tmp_path
    bridge.close()
    server.set_bridge(None)


# ------------------------------------------------------------------- new_model
def test_new_model(env):
    app, tmp = env
    target = str(tmp / "new" / "portal.std")
    out = run(server.new_model, file_path=target)
    assert "Folder does not exist" in out["error"]["message"]

    target = str(tmp / "portal.std")
    out = run(server.new_model, file_path=target)
    assert out["status"] == "confirmation_required"      # frame.std is open
    assert app.model_path.endswith("frame.std")

    out = run(server.new_model, file_path=target, units="kN_mm",
              job_info={"job_name": "Portal", "engineer": "MH"},
              if_model_open="switch_without_saving")
    assert out["status"] == "ok", out
    assert out["created"] is True and out["model_file"] == os.path.abspath(target)
    assert out["input_units"]["preset"] == "kN_mm"
    assert out["counts"]["nodes"] == 0
    assert app.job_info[0] == "Portal" and app.job_info[2] == "MH"
    assert out["api_version"]["bridge"] == "0.8.1"

    out = run(server.new_model, file_path=target, if_model_open="switch_without_saving")
    assert "already exists" in out["error"]["message"]
    out = run(server.new_model, file_path=str(tmp / "x.std"), job_info={"colour": "red"})
    assert "Unknown job_info" in out["error"]["message"]


# -------------------------------------------------------------------- supports
def test_assign_supports(env):
    app, _ = env
    out = run(server.assign_supports, node_ids=["5-6"], support_type="pinned")
    assert out["status"] == "ok", out
    assert out["nodes"] == [{"node": 5, "support": "pinned"}, {"node": 6, "support": "pinned"}]
    assert app.support_specs[app.supports[5]][0] == 1

    out = run(server.assign_supports, node_ids=[1], support_type="fixed_but",
              released=["MZ"], springs={"FY": 5000.0}, units="kN_mm")
    assert out["status"] == "ok", out
    node = out["nodes"][0]
    assert node["replaced"] == "fixed"
    assert node["released"] == ["MZ"]
    assert node["springs"] == ["FY"]
    released, springs = app.support_specs[app.supports[1]][1:]
    assert released == [0, 0, 0, 0, 0, 1]
    assert springs[1] == pytest.approx(5000.0 * 1000)    # kN/mm -> kN/m (base)


def test_assign_supports_validation(env):
    app, _ = env
    out = run(server.assign_supports, node_ids=[1], support_type="fixed", released=["MZ"])
    assert "only to support_type='fixed_but'" in out["error"]["message"]
    out = run(server.assign_supports, node_ids=[1], support_type="fixed_but")
    assert "at least one released" in out["error"]["message"]
    out = run(server.assign_supports, node_ids=[99], support_type="fixed")
    assert out["error"]["details"]["missing"] == [99]
    out = run(server.assign_supports, node_ids=[1], support_type="fixed_but",
              released=["FY"], springs={"FY": 10})
    assert "both fully released and a spring" in out["error"]["message"]
    app.results_available = True
    out = run(server.assign_supports, node_ids=[5], support_type="fixed")
    assert out["status"] == "confirmation_required" and 5 not in app.supports


# -------------------------------------------------------------------- material
def test_define_material(env):
    app, _ = env
    out = run(server.define_material, name="S355", elasticity=210, poisson=0.3,
              density=7.85e-8, units="kN_mm", member_ids=["1-2"])   # 210 kN/mm2 = 210 GPa
    assert out["status"] == "ok", out
    assert out["stored"]["E"] == pytest.approx(210)
    assert out["stored"]["G"] == pytest.approx(210 / 2.6, rel=1e-5)
    assert out["stored"]["density"] == pytest.approx(7.85e-8)
    assert app.materials["S355"][0] == pytest.approx(2.1e8)        # kN/m2 in the model
    assert app.materials["S355"][3] == pytest.approx(78.5)          # kN/m3
    assert out["assigned_to_members"] == [1, 2] and app.beam_material[2] == "S355"

    out = run(server.define_material, name="S355", elasticity=1, poisson=0.3, density=1)
    assert "already exists" in out["error"]["message"]
    out = run(server.define_material, name="9bad", elasticity=1, poisson=0.3, density=1)
    assert "must start with a letter" in out["error"]["message"]


# ---------------------------------------------------------------- member specs
def test_assign_member_specs(env):
    app, _ = env
    out = run(server.assign_member_specs, member_ids=[5, 6], release_start=["MZ"],
              release_end=["MY", "MZ"])
    assert out["status"] == "ok", out
    assert app.member_release[(5, 0)] == [0, 0, 0, 0, 0, 1]
    assert app.member_release[(6, 1)] == [0, 0, 0, 0, 1, 1]
    assert out["applied"]["release_end"]["verified"] is True

    out = run(server.assign_member_specs, member_ids=[3], member_type="truss", beta_angle=90)
    assert out["status"] == "ok"
    assert app.member_type[3] == 0 and app.beta[3] == 90

    out = run(server.list_definitions)
    attrs = {i["member"]: i for i in out["member_attributes"]["items"]}
    assert attrs[5]["release_start"] == ["MZ"] and attrs[6]["release_end"] == ["MY", "MZ"]
    assert attrs[3] == {"member": 3, "member_type": "truss", "beta_angle": 90.0}

    out = run(server.assign_member_specs, member_ids=[3], member_type="truss",
              release_start=["MZ"])
    assert "Releases do not apply" in out["error"]["message"]
    out = run(server.assign_member_specs, member_ids=[3])
    assert "at least one" in out["error"]["message"]


# ------------------------------------------------------------------ load cases
def test_load_cases_self_weight_and_combinations(env):
    app, _ = env
    out = run(server.define_load_case, title="SNOW", load_type="snow")
    assert out["status"] == "ok", out
    assert out["load_case"] == {"number": 4, "title": "SNOW", "load_type": "snow",
                                "type_verified": True}
    out = run(server.define_load_case, title="snow", load_type="live")
    assert "already exists" in out["error"]["message"]

    out = run(server.add_self_weight, load_case="DEAD")
    assert out["status"] == "ok" and app.selfweight == [(1, 2, -1.0)]
    out = run(server.add_self_weight, load_case="101")
    assert "primary load cases" in out["error"]["message"]

    out = run(server.define_combination, title="1.2D+1.6L+0.5S",
              terms=[{"load_case": "DEAD", "factor": 1.2}, {"load_case": 2, "factor": 1.6},
                     {"load_case": "SNOW", "factor": 0.5}])
    assert out["status"] == "ok", out
    combo = out["combination"]
    assert combo["number"] == 102 and combo["verified"] is True
    assert combo["terms"] == [{"load_case": 1, "factor": 1.2}, {"load_case": 2, "factor": 1.6},
                              {"load_case": 4, "factor": 0.5}]
    out = run(server.define_combination, title="x", terms=[{"load_case": 1, "factor": 1}],
              number=101)
    assert "already used" in out["error"]["message"]
    out = run(server.define_combination, title="x",
              terms=[{"load_case": 1, "factor": 1}, {"load_case": "DEAD", "factor": 2}])
    assert "appears twice" in out["error"]["message"]


# ------------------------------------------------------------------- load read-back
def test_load_values_read_back(env):
    app, _ = env
    out = run(server.assign_point_or_member_load, target_type="member", object_ids=[5],
              load_case="LIVE", values=[-12.0], load_type="uniform", units="kN_mm")
    assert out["status"] == "ok", out
    assert out["stored_on_first_entity"] == {"direction": "GY", "w": -12.0, "d1": 0.0, "d2": 0.0,
                                             "d3": 0.0, "matches_request": True}
    out = run(server.assign_point_or_member_load, target_type="node", object_ids=[5],
              load_case="WIND X", values=[3.0], direction="GX", units="kip_ft")
    assert out["stored_on_first_entity"]["FX"] == pytest.approx(3.0)
    assert out["stored_on_first_entity"]["matches_request"] is True


# ------------------------------------------------------------------- stability
def test_check_stability(env):
    app, _ = env
    out = run(server.check_stability)
    assert out["status"] == "ok", out
    assert out["stable"] is True and out["unstable_nodes"] == []

    app.unstable_nodes = [(5, "FX"), (5, "MZ"), (6, "FX")]
    out = run(server.check_stability, confirm_overwrite_results=True)
    assert out["stable"] is False
    assert out["unstable_nodes"] == [{"node": 5, "directions": ["FX", "MZ"]},
                                     {"node": 6, "directions": ["FX"]}]
    assert len(out["warnings"]) == 3 and out["hint"]


# ------------------------------------------------------- exit gate (simulated)
def test_build_two_bay_portal_from_scratch(env):
    """The Phase 1 exit-gate sequence, end to end through the tools."""
    app, tmp = env
    target = str(tmp / "two_bay.std")
    assert run(server.new_model, file_path=target,
               if_model_open="switch_without_saving")["status"] == "ok"
    members = [((0, 0, 0), (0, 4, 0)), ((6, 0, 0), (6, 4, 0)), ((12, 0, 0), (12, 4, 0)),
               ((0, 4, 0), (6, 4, 0)), ((6, 4, 0), (12, 4, 0))]
    app.table_catalogue = {7: {"HE200B", "IPE300"}}
    ids = []
    for i, (a, b) in enumerate(members):
        out = run(server.create_beam_element, start_xyz=list(a), end_xyz=list(b),
                  section_name="HE200B" if i < 3 else "IPE300", section_table="European")
        assert out["status"] == "ok", out
        ids.append(out["member_id"])
    assert len(app.nodes) == 6 and len(app.beams) == 5
    assert run(server.assign_supports, node_ids=[1, 3, 5],
               support_type="fixed")["status"] == "ok"
    assert run(server.assign_member_specs, member_ids=ids[3:], release_start=["MZ"],
               release_end=["MZ"])["status"] == "ok"
    for title, kind in (("DEAD", "dead"), ("LIVE", "live"), ("WIND", "wind")):
        assert run(server.define_load_case, title=title, load_type=kind)["status"] == "ok"
    assert run(server.add_self_weight, load_case="DEAD")["status"] == "ok"
    for terms in ([("DEAD", 1.4)], [("DEAD", 1.2), ("LIVE", 1.6)],
                  [("DEAD", 1.2), ("LIVE", 1.0), ("WIND", 1.6)]):
        out = run(server.define_combination, title="ULS",
                  terms=[{"load_case": c, "factor": f} for c, f in terms])
        assert out["status"] == "ok", out
    out = run(server.check_stability, add_perform_analysis_if_missing=True)
    assert out["status"] == "ok" and out["stable"] is True, out
