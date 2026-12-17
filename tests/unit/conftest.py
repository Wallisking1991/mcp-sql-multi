"""Load a disposable copy beside test-only configuration, outside the caller's cwd."""

import importlib
import json
import os
import runpy
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pyodbc
import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCES = runpy.run_path(str(ROOT / "scripts" / "check.py"))["SOURCES"]


@pytest.fixture
def service(tmp_path, monkeypatch):
    folder = tmp_path / "app"
    folder.mkdir()
    for name in SOURCES:
        shutil.copyfile(ROOT / name, folder / name)
    base = {"server": "example.invalid", "database": "Fixture"}
    reader = dict(base, user="tester", password_env="MCP_TEST_PASSWORD")
    targets = {
        "reader": reader,
        "writer": dict(reader, readonly=False, port=1500, trust_cert=True, auth="sql"),
        "interactive": dict(base, auth="aad-interactive"),
        "integrated": dict(base, auth="aad-integrated"),
        "broker": dict(base, auth="aad-broker"),
        "app": dict(
            base,
            auth="aad-service-principal",
            client_id="client",
            client_secret_env="MCP_TEST_SECRET",
        ),
    }
    (folder / "connections.json").write_text(json.dumps(targets), encoding="utf-8")
    (folder / ".env").write_text(
        "MCP_TEST_PASSWORD=fixture\nMCP_TEST_SECRET=ignored\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(folder))
    with (
        patch.dict(os.environ, MCP_TEST_SECRET="from-environment"),
        patch.object(pyodbc, "connect", side_effect=AssertionError("Unexpected database access")),
    ):
        os.environ.pop("MCP_TEST_PASSWORD", None)
        try:
            yield importlib.import_module("server")
        finally:
            for name in SOURCES:
                sys.modules.pop(Path(name).stem, None)
