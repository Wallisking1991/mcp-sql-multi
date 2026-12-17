"""The same folder contains the entry point and its private configuration."""

import asyncio
import json
import struct
from pathlib import Path
from unittest.mock import patch

import pyodbc
import pytest
from fastmcp.exceptions import ToolError


def test_shipped_example_passes_runtime_validation(service):
    path = Path(__file__).resolve().parents[2] / "connections.example.json"
    examples = service.db.load_targets(path)
    assert examples["actions"]["sql_mode"] == "tools_only"
    assert examples["review"]["sql_mode"] == "confirm"


def test_discovery_uses_script_config_without_connecting(service):
    rows = json.loads(service.list_databases())
    assert rows[0] == {
        "name": "reader",
        "server": "example.invalid",
        "database": "Fixture",
        "auth": "sql",
        "readonly": True,
    }
    assert {row["name"] for row in rows if not row["readonly"]} == {"writer"}


@pytest.mark.parametrize(
    "target, expected",
    [
        ("reader", "UID=tester;PWD=fixture;"),
        ("writer", "UID=tester;PWD=fixture;"),
        ("integrated", "Authentication=ActiveDirectoryIntegrated;"),
        ("interactive", "Authentication=ActiveDirectoryInteractive;"),
        ("app", "UID=client;PWD=from-environment;Authentication=ActiveDirectoryServicePrincipal;"),
    ],
)
def test_authentication_sent_to_odbc(service, target, expected):
    with patch.object(pyodbc, "connect") as connect:
        service.db.get_connection(target)
    connection = connect.call_args.args[0]
    assert connection.endswith(expected)
    assert "Encrypt=yes;" in connection
    assert connect.call_args.kwargs == {"autocommit": True}
    if target == "writer":
        assert "SERVER=example.invalid,1500;" in connection
        assert "TrustServerCertificate=yes;" in connection
    else:
        assert "SERVER=example.invalid,1433;" in connection
        assert "TrustServerCertificate=no;" in connection


def test_broker_hands_a_token_to_odbc_without_password(service):
    with (
        patch("azure.identity.broker.InteractiveBrowserBrokerCredential") as credential,
        patch.object(pyodbc, "connect") as connect,
    ):
        credential.return_value.get_token.return_value.token = "az"
        service.db.get_connection("broker")
    credential.return_value.get_token.assert_called_once_with(
        "https://database.windows.net/.default"
    )
    assert connect.call_args.kwargs["attrs_before"] == {1256: struct.pack("<I", 4) + b"a\0z\0"}
    assert all(k not in connect.call_args.args[0] for k in ("PWD=", "UID=", "Authentication="))


def test_unconfigured_target_is_reported_without_connecting(service):
    with pytest.raises(ToolError, match="Unknown database 'missing'"):
        asyncio.run(service.run_query("missing", "SELECT 1", None))


@pytest.mark.parametrize(
    "change",
    [
        {"port": 0},
        {"port": True},
        {"port": 65536},
        {"database": " "},
        {"user": ""},
        {"auth": "bad"},
        {"readonly": "false"},
        {"trust_cert": 1},
        {"passwrod_env": "FOO"},
        {"password": "private-value"},
        {"server": "db;other=x"},
        {"password_env": ""},
        {"readonly": False, "sql_mode": "confirmm"},
        {"create_database": {}},
        {"readonly": False, "create_database": True},
        {"readonly": False, "create_database": {"data_dir": "relative"}},
        {"readonly": False, "create_database": {"database": "new"}},
        {"readonly": False, "maintenance": {"backup_dir": ".."}},
        {"readonly": False, "maintenance": {"backup_dir": "D:/data", "timeout_seconds": -1}},
        {
            "readonly": False,
            "updates": {
                "change": {
                    "schema": "dbo",
                    "table": "T",
                    "key": "id",
                    "columns": ["id"],
                    "max_rows": 1,
                }
            },
        },
        {
            "readonly": False,
            "updates": {
                "change": {
                    "schema": "dbo",
                    "table": "T",
                    "key": "id",
                    "columns": ["status"],
                    "max_rows": 0,
                }
            },
        },
    ],
)
def test_invalid_configuration_fails_before_login(service, tmp_path, change):
    cfg = dict(server="db", database="sample", user="demo", password_env="DB_PASS")
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"dev": {**cfg, **change}}), encoding="utf8")
    with pytest.raises(ValueError, match="dev") as err:
        service.db.load_targets(path)
    assert "private-value" not in str(err.value)


def test_duplicate_targets_never_silently_replace_each_other(service, tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text('{"dev": {}, "dev": {}}', encoding="utf8")
    with pytest.raises(ValueError, match="Duplicate"):
        service.db.load_targets(path)


@pytest.mark.parametrize(
    "auth", ["sql", "aad-integrated", "aad-interactive", "aad-service-principal", "aad-broker"]
)
def test_tenant_only_allowed_for_broker(service, tmp_path, auth):
    path = tmp_path / "tenant.json"
    cfg = dict(server="db", database="sample", tenant_id="example", auth=auth)
    if auth == "sql":
        cfg.update(user="demo", password_env="DB_PASS")
    if auth == "aad-service-principal":
        cfg.update(client_id="abc", client_secret_env="CLIENT_SECRET")
    path.write_text(json.dumps({"dev": cfg}), encoding="utf8")
    if auth == "aad-broker":
        assert service.db.load_targets(path)["dev"]["tenant_id"] == "example"
    else:
        with pytest.raises(ValueError, match="tenant_id"):
            service.db.load_targets(path)


def test_password_delimiters_are_preserved(service, monkeypatch):
    monkeypatch.setenv("MCP_TEST_PASSWORD", "a;b}c")
    with patch.object(pyodbc, "connect") as connect:
        service.db.get_connection("reader")
    assert connect.call_args.args[0].endswith("PWD={a;b}}c};")


def test_missing_secret_fails_only_affected_target(service, monkeypatch):
    monkeypatch.delenv("MCP_TEST_PASSWORD")
    with pytest.raises(ValueError, match="MCP_TEST_PASSWORD"):
        service.db.get_connection("reader")
    assert service.db.list_targets()
