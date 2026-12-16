"""Exercise a separate MCP process and a disposable LocalDB, including the release smoke test."""

import subprocess
import sys
from pathlib import Path

import pytest

SMOKE = Path(__file__).with_name("smoke.py")


def test_stdio_discovery():
    subprocess.run([sys.executable, "-I", str(SMOKE), "discovery"], check=True, timeout=90)


@pytest.mark.localdb
def test_queries_against_isolated_sql_server():
    subprocess.run([sys.executable, "-I", str(SMOKE), "localdb"], check=True, timeout=180)
