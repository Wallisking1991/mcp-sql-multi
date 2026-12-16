"""Use ODBC doubles for drop/timeout cases that cannot be reproduced reliably on LocalDB."""

import json
from unittest.mock import MagicMock, patch

import pyodbc
import pytest


def connection(rows=1):
    conn = MagicMock()
    cursor = conn.cursor.return_value
    cursor.description = [("n",)]
    cursor.fetchmany.side_effect = lambda limit: [(v,) for v in range(min(rows, limit))]
    cursor.fetchone.return_value = (1000,) if rows > 1000 else None
    return conn


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO Items VALUES (1)",
        "SELECT 1; DELETE FROM Items",
        "ALTER TABLE Items ADD label int",
        "EXEC dbo.Proc",
        "SELECT n INTO NewItems FROM Items",
    ],
)
def test_readonly_refuses_mutations_before_odbc(service, sql):
    assert service.run_query("reader", sql).startswith("Refused:")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'DELETE; INSERT' AS label",
        "/* UPDATE */ SELECT 1",
        "WITH t AS (SELECT 1 AS n) SELECT n FROM t",
    ],
)
def test_read_queries_are_sent_unchanged_with_a_timeout(service, sql):
    conn = connection()
    with patch.object(pyodbc, "connect", return_value=conn):
        assert json.loads(service.run_query("reader", sql)) == [{"n": 0}]
    conn.cursor.return_value.execute.assert_called_once_with(sql, [])
    assert conn.timeout == 60


@pytest.mark.parametrize("size", [0, 999, 1000, 1001])
def test_only_overflow_is_marked_as_incomplete(service, size):
    with patch.object(pyodbc, "connect", return_value=connection(size)):
        result = service.run_query("reader", "SELECT n FROM Items")
    if size > 1000:
        warning, result = result.split("\n", 1)
        assert "MORE ROWS EXIST" in warning
    rows = json.loads(result)
    assert len(rows) == min(size, 1000)


def test_dropped_read_reconnects_once(service):
    bad = connection()
    bad.cursor.return_value.execute.side_effect = pyodbc.Error("08S01", "lost")
    with patch.object(pyodbc, "connect", side_effect=[bad, connection()]):
        assert json.loads(service.run_query("reader", "SELECT 1")) == [{"n": 0}]
    bad.close.assert_called_once()


def test_dead_idle_handle_is_replaced(service):
    stale = connection()
    with patch.object(pyodbc, "connect", side_effect=[stale, connection(2)]):
        assert len(json.loads(service.run_query("reader", "SELECT 1"))) == 1
        stale.cursor.return_value.execute.side_effect = pyodbc.Error("08003", "lost")
        assert len(json.loads(service.run_query("reader", "SELECT n FROM Items"))) == 2


def test_second_drop_returns_an_error(service):
    with patch.object(pyodbc, "connect", side_effect=pyodbc.Error("08S01", "lost")) as connect:
        assert "after reconnect" in service.run_query("reader", "SELECT 1")
    assert connect.call_count == 2


@pytest.mark.parametrize(
    "state, target, sql",
    [
        ("HYT00", "reader", "SELECT 1"),
        ("HYT01", "reader", "SELECT 1"),
        ("42000", "reader", "SELECT 1"),
        ("08S01", "writer", "UPDATE Items SET n = 2"),
    ],
)
def test_no_retry_after_timeout_invalid_sql_or_ambiguous_write(service, state, target, sql):
    conn = connection()
    conn.cursor.return_value.execute.side_effect = pyodbc.Error(state, "fixture")
    with patch.object(pyodbc, "connect", return_value=conn) as connect:
        result = service.run_query(target, sql)
    assert "Error against" in result and state in result
    assert connect.call_count == 1


def test_successful_write_preserves_row_count_text(service):
    conn = connection()
    conn.cursor.return_value.description = None
    conn.cursor.return_value.rowcount = 2
    with patch.object(pyodbc, "connect", return_value=conn):
        assert service.run_query("writer", "UPDATE Items SET n = 2") == "OK (2 rows affected)."
