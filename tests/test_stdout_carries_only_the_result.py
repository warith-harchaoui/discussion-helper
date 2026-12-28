"""
Standard output carries the result, and the journal goes to standard error.

``main()`` called ``osh.init_logging()`` bare, and that function writes to
stdout unless told otherwise. Any INFO line an adapter logged during ``talk
--json`` then landed in the middle of the JSON, and ``jq`` refused the whole
transcript. The rehearsal stand-ins log nothing, so the test logs one line
itself, through the real entry point, and checks where it lands.

Author
------
Warith HARCHAOUI — https://linkedin.com/in/warith-harchaoui
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A stand-in for an adapter that logs while the conversation runs.
PROBE = """
import logging
import discussion_helper.cli as m

real = m.cli

def cli():
    logging.getLogger("discussion_helper.probe").warning("journal line")
    real()

m.cli = cli
m.main()
"""


def test_a_journal_line_never_lands_in_the_json() -> None:
    """``rehearse --json`` stays parseable while something logs."""
    path = os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])
    env = {**os.environ, "PYTHONPATH": path}
    done = subprocess.run(
        [sys.executable, "-c", PROBE, "rehearse", "--json", "bonjour"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-1500:]
    assert json.loads(done.stdout)["data"]["utterances"][0]["text"] == "bonjour"
    assert "journal line" in done.stderr
