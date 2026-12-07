import os
import subprocess
import sys
from pathlib import Path


def test_oauth_flow(tmp_path):
    env = dict(os.environ, PUBLIC_URL="http://localhost", OWNER_ID="admin", OWNER_PASSWORD="owner-pass-123",
               MCP_AUTH_TOKEN="static-owner-token", DATA_DIR=str(tmp_path))
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, "tests/oauth_flow.py"], cwd=root, env=env | {"PYTHONPATH": str(root)},
                       capture_output=True, text=True, timeout=120)
    assert "OAUTH_FLOW_OK" in r.stdout and "CIMD_OK" in r.stdout, r.stdout[-3000:] + r.stderr[-5000:]
