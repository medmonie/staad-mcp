"""Make the server modules importable when pytest runs from any folder; keep every file the server writes (change
log, exports) in a temporary folder."""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The fake reloads instantly; do not wait out the real STAAD.Pro reload in tests.
os.environ.setdefault("STAAD_MCP_RELOAD_WINDOW", "0")
os.environ.setdefault("STAAD_MCP_OUTPUT", tempfile.mkdtemp(prefix="staad_mcp_test_output_"))
