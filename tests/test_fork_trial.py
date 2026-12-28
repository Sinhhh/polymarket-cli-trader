"""scripts/try_approve_on_fork.py never prints the key in an RPC server's URL."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "try_approve_on_fork.py"

# Starts like anvil. Then every call fails, and the message names the server's URL.
ANVIL = r"""#!{python}
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
url = sys.argv[sys.argv.index("--fork-url") + 1]
known = {{"eth_chainId": "0x89", "eth_getCode": "0x01", "eth_blockNumber": "0x1"}}
if "{fails}" == "start":
    known = {{}}

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        said = "error sending request for url (" + url.replace("?", "/?") + ")"
        a = {{"result": known[q["method"]]}} if q["method"] in known else {{"error": {{"message": said}}}}
        raw = json.dumps(a).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def log_message(self, *a): pass

HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
"""


@pytest.mark.parametrize("fails", ["start", "midway"])
@pytest.mark.parametrize("given", ["flag", "environment"])
@pytest.mark.parametrize(
    "url",
    [
        "https://polygon.example.com/v2/s3cretKey",
        "https://polygon.example.com?apikey=s3cretKey",
        "https://user:s3cretKey@polygon.example.com",
    ],
)
def test_the_key_is_never_printed(
    tmp_path: Path, url: str, fails: str, given: str
) -> None:
    anvil = tmp_path / "anvil"
    anvil.write_text(ANVIL.format(python=sys.executable, fails=fails), "utf-8")
    anvil.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    # The stand-in for anvil never connects, so the public servers are not reached either.
    env["POLYGON_RPC_URL"] = url if given == "environment" else ""
    flags = ["--fork-url", url] if given == "flag" else []
    p = subprocess.run(
        [sys.executable, str(SCRIPT), *flags],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    shown = p.stdout + p.stderr
    assert p.returncode != 0
    assert "error sending request" in shown  # what happened is still said
    assert "s3cretKey" not in shown, shown
