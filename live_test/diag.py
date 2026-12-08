"""Read-only diagnostic: what a FRESH OpenSTAAD connection sees right now."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from staad_bridge import STAADBridge  # noqa: E402

out = open(os.path.join(HERE, "diag_log.txt"), "w", encoding="utf-8")
b = STAADBridge()


def probe(label, fn):
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001
        value = f"{type(exc).__name__}: {exc}"
    out.write(f"{label}: {value!r}\n")
    out.flush()


def raw_path(full):
    def run():
        m = b._worker.marshal
        o = m.out_bstr()
        rc = b._call("Root", "GetSTAADFile", o.ref, full)
        return (rc, o.value)
    return run


probe("attach (no model required)", lambda: b.submit("_attach", require_model=False).result())
probe("GetSTAADFile full", lambda: b._worker.submit(raw_path(True)).result())
probe("GetSTAADFile name", lambda: b._worker.submit(raw_path(False)).result())
probe("GetNodeCount", lambda: b.call_openstaad("Geometry", "GetNodeCount"))
probe("GetMemberCount", lambda: b.call_openstaad("Geometry", "GetMemberCount"))
probe("node 7", lambda: b.submit("_node_xyz", 7).result())
probe("AreResultsAvailable", lambda: b.call_openstaad("Output", "AreResultsAvailable"))
b.close()
out.write("DONE\n")
out.close()
