"""The same folder contains the entry point and its private configuration."""

import json
import struct
from unittest.mock import patch

import pyodbc
import pytest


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
    assert "Unknown database 'missing'" in service.run_query("missing", "SELECT 1")
