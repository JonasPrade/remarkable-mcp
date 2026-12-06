"""Run the Playwright bridge test (tests/canvas_bridge) against the canvas MCP App."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BRIDGE = Path(__file__).parent / "tests" / "canvas_bridge"


def _node_has_playwright() -> bool:
    node = shutil.which("node")
    if not node:
        return False
    try:
        r = subprocess.run([node, "-e", "require('playwright')"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


@pytest.mark.skipif(not _node_has_playwright(), reason="node + playwright not available")
def test_canvas_bridge(tmp_path):
    subprocess.run(
        [sys.executable, str(BRIDGE / "fixtures.py"), str(tmp_path)],
        check=True,
        cwd=Path(__file__).parent,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent)},
    )
    r = subprocess.run(
        [
            "node",
            str(BRIDGE / "run.js"),
            str(tmp_path / "canvas.html"),
            str(tmp_path / "fixtures.json"),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "FAIL" not in r.stdout
