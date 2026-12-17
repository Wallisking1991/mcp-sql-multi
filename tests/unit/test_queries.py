"""Use ODBC doubles for drop/timeout cases that cannot be reproduced reliably on LocalDB."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pyodbc
import pytest
from fastmcp.exceptions import ToolError
from mcp_types import ElicitResult
from mcp_types.version import LATEST_MODERN_VERSION


def query(service, database, sql):
    return asyncio.run(service.run_query(database, sql, None))


def connection(rows=1):
    conn = MagicMock()
    conn.getinfo.return_value = "Fixture"
    conn.execute.return_value.fetchone.return_value = ("test-user", "test-login")
    cursor = conn.cursor.return_value
    cursor.nextset.return_value = False
    cursor.description = [("n",)]
    cursor.fetchmany.side_effect = lambda limit: [(v,) for v in range(min(rows, limit))]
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
    with pytest.raises(ToolError, match="Refused:"):
        query(service, "reader", sql)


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
        assert json.loads(query(service, "reader", sql)) == [{"n": 0}]
    conn.cursor.return_value.execute.assert_called_once_with(sql, [])
    assert conn.timeout == 60


@pytest.mark.parametrize("size", [0, 999, 1000, 1001])
def test_only_overflow_is_marked_as_incomplete(service, size):
    with patch.object(pyodbc, "connect", return_value=connection(size)):
        result = query(service, "reader", "SELECT n FROM Items")
    if size > 1000:
        warning, result = result.split("\n", 1)
        assert "MORE ROWS EXIST" in warning
    rows = json.loads(result)
    assert len(rows) == min(size, 1000)


def test_dropped_read_reconnects_once(service):
    bad = connection()
    bad.cursor.return_value.execute.side_effect = pyodbc.Error("08S01", "lost")
    with patch.object(pyodbc, "connect", side_effect=[bad, connection()]):
        assert json.loads(query(service, "reader", "SELECT 1")) == [{"n": 0}]
    bad.close.assert_called_once()


def test_successive_calls_get_independent_sessions(service):
    first, second = connection(), connection(2)
    with patch.object(pyodbc, "connect", side_effect=[first, second]):
        assert len(json.loads(query(service, "reader", "SELECT 1"))) == 1
        first.close.assert_called_once()
        assert len(json.loads(query(service, "reader", "SELECT n FROM Items"))) == 2
        second.close.assert_called_once()


def test_second_drop_returns_an_error(service):
    with patch.object(pyodbc, "connect", side_effect=pyodbc.Error("08S01", "lost")) as connect:
        with pytest.raises(ToolError, match="after reconnect"):
            query(service, "reader", "SELECT 1")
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
        with pytest.raises(ToolError, match="Error against.*" + state):
            query(service, target, sql)
    assert connect.call_count == 1


def test_query_entry_point_enforces_target_mode(service, monkeypatch):
    monkeypatch.setitem(service.db.target("writer"), "sql_mode", "tools_only")
    with pytest.raises(ToolError, match="dedicated tools"):
        asyncio.run(service.run_query("writer", "UPDATE Items SET n=1", None))


def test_successful_write_preserves_row_count_text(service):
    conn = connection()
    conn.cursor.return_value.description = None
    conn.cursor.return_value.rowcount = 2
    with patch.object(pyodbc, "connect", return_value=conn):
        assert query(service, "writer", "UPDATE Items SET n = 2") == "OK (2 rows affected)."


def test_duplicate_and_empty_column_names_never_lose_data(service):
    conn = connection()
    cursor = conn.cursor.return_value
    cursor.description = [("id",), ("id",), ("id_2",), ("",), ("",)]
    cursor.fetchmany.side_effect = None
    cursor.fetchmany.return_value = [(1, 2, 3, 4, 5)]
    with patch.object(pyodbc, "connect", return_value=conn):
        data = json.loads(query(service, "reader", "SELECT 1 id,2 id,3 id_2,4,5"))
    assert list(data[0].values()) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("sql", ["USE tempdb", "BEGIN /*note*/ TRAN", "COMMIT", "ROLLBACK"])
def test_managed_batches_reject_session_control(service, sql):
    with pytest.raises(ToolError, match="managed"):
        query(service, "writer", sql)


def test_wrong_catalog_never_runs_a_batch(service):
    conn = connection()
    conn.getinfo.return_value = "WrongCatalog"
    with patch.object(pyodbc, "connect", return_value=conn):
        with pytest.raises(ToolError, match="does not match"):
            query(service, "writer", "UPDATE Items SET n=1")
    conn.cursor.return_value.execute.assert_not_called()
    conn.close.assert_called_once()


def test_commit_acknowledgement_loss_is_never_replayed(service):
    conn = connection()
    conn.commit.side_effect = pyodbc.Error("08S01", "lost")
    with patch.object(pyodbc, "connect", return_value=conn) as connect:
        with pytest.raises(ToolError, match="Commit outcome unknown"):
            query(service, "writer", "UPDATE Items SET n=1")
    assert connect.call_count == 1
    conn.close.assert_called_once()


def test_late_failure_after_truncation_rolls_back_without_replay(service):
    conn = connection(1001)
    conn.cursor.return_value.nextset.side_effect = pyodbc.Error("08S01", "lost")
    with patch.object(pyodbc, "connect", return_value=conn) as connect:
        with pytest.raises(ToolError, match="08S01"):
            query(service, "writer", "SELECT n FROM Items; UPDATE Items SET n=1")
    assert connect.call_count == 1
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()


def test_rollback_failure_is_explicit(service):
    conn = connection()
    conn.cursor.return_value.nextset.side_effect = pyodbc.Error("42000", "late error")
    conn.rollback.side_effect = pyodbc.Error("08S01", "lost")
    with patch.object(pyodbc, "connect", return_value=conn):
        with pytest.raises(ToolError, match="Rollback unconfirmed.*late error"):
            query(service, "writer", "UPDATE Items SET n=1")
    conn.commit.assert_not_called()
    conn.close.assert_called_once()


def test_combined_limit_does_not_skip_remaining_results(service):
    conn = connection()
    cursor = conn.cursor.return_value
    cursor.nextset.side_effect = [True, True, False]
    cursor.fetchmany.side_effect = [[(i,) for i in range(999)], [(1,), (2,)], [(3,)]]
    with patch.object(pyodbc, "connect", return_value=conn):
        data = json.loads(query(service, "reader", "SELECT n FROM Items; SELECT 1; SELECT 3"))
    first, second, third = data["results"]
    assert len(first["rows"]) == 999 and not first["truncated"]
    assert second == {"rows": [{"n": 1}], "truncated": True}
    assert third == {"rows": [], "truncated": True}


def test_cancelled_tool_does_not_commit_after_client_has_stopped_waiting(service, tmp_path):
    started, release = threading.Event(), threading.Event()
    conn = connection()

    def delayed(*args):
        started.set()
        assert release.wait(10)

    async def cancel():
        task = asyncio.create_task(
            service.mcp.call_tool(
                "run_query", {"database": "writer", "sql": "UPDATE Items SET n=1"}
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    conn.cursor.return_value.execute.side_effect = delayed
    with patch.object(pyodbc, "connect", return_value=conn):
        asyncio.run(cancel())
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    events = audit_rows(tmp_path)
    cancelled = next(e for e in events if e["status"] == "cancelled")
    assert any(
        e.get("rollback") == "confirmed"
        and e["id"] == cancelled["id"]
        and e.get("kind") == "transaction"
        for e in events
    )


def audit_rows(tmp_path):
    return [
        json.loads(line)
        for log in (tmp_path / "app/local/sql-audit").glob("*.jsonl")
        for line in log.read_text(encoding="utf8").splitlines()
    ]


@pytest.mark.parametrize("lost,expected", [(False, "confirmed"), (True, "unknown")])
def test_cancelled_request_retains_commit_outcome(service, tmp_path, lost, expected):
    started, release = threading.Event(), threading.Event()
    conn = connection()

    def commit():
        started.set()
        assert release.wait(10)
        if lost:
            raise pyodbc.Error("08S01", "connection lost")

    conn.commit.side_effect = commit

    async def cancel():
        task = asyncio.create_task(
            service.mcp.call_tool(
                "run_query", {"database": "writer", "sql": "UPDATE Items SET n=1"}
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    with patch.object(pyodbc, "connect", return_value=conn):
        asyncio.run(cancel())
    events = audit_rows(tmp_path)
    cancelled = next(e for e in events if e["status"] == "cancelled")
    assert any(
        e.get("commit") == expected
        and e["id"] == cancelled["id"]
        and e.get("kind") == "transaction"
        for e in events
    ), events
    conn.commit.assert_called_once()


def test_modern_approval_is_bound_to_operation_and_consumed_once(service, monkeypatch):
    monkeypatch.setitem(service.db.target("writer"), "sql_mode", "confirm")
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(protocol_version=LATEST_MODERN_VERSION),
        request_state=None,
        input_responses=None,
    )

    async def approve():
        ctx.input_responses = None
        initial = await service.run_query("writer", "SELECT 1", ctx)
        ctx.request_state = initial.request_state
        ctx.input_responses = {
            "confirm": ElicitResult(
                action="accept", content={"value": True, "approver": "reviewer-42"}
            )
        }

    async def exercise():
        await approve()
        with pytest.raises(ToolError, match="operation changed"):
            await service.run_query("writer", "SELECT 2", ctx)
        with pytest.raises(ToolError, match="already used"):
            await service.run_query("writer", "SELECT 1", ctx)
        await approve()
        await service.run_query("writer", "SELECT 1", ctx)
        with pytest.raises(ToolError, match="already used"):
            await service.run_query("writer", "SELECT 1", ctx)

    with patch.object(pyodbc, "connect", return_value=connection()) as connect:
        asyncio.run(exercise())
        connect.assert_called_once()


def test_create_with_server_defaults_never_retries_unknown_outcome(service, monkeypatch, tmp_path):
    monkeypatch.setitem(service.db.target("writer"), "create_database", {})
    conn = connection()
    cursor = conn.cursor.return_value
    cursor.execute.return_value.fetchval.return_value = None
    cursor.execute.side_effect = [cursor.execute.return_value, pyodbc.Error("08S01", "lost")]
    with (
        patch.object(pyodbc, "connect", return_value=conn) as connect,
        patch.object(service.activity, "confirm", return_value=None),
        pytest.raises(ToolError, match="creation unconfirmed"),
    ):
        asyncio.run(
            service.mcp.call_tool("create_database", {"database": "writer", "name": "ExampleNew"})
        )
    connect.assert_called_once()
    cursor.execute.assert_called_with("CREATE DATABASE [ExampleNew]")
    assert cursor.execute.call_count == 2 and connect.call_args.kwargs["autocommit"]
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    assert any(e["kind"] == "autocommit" and e["status"] == "unknown" for e in audit_rows(tmp_path))


def test_schema_audit_keeps_both_database_identities(service, tmp_path):
    a, b = connection(), connection()
    for name, c in [("one", a), ("two", b)]:
        c.execute.return_value.fetchone.return_value = (name, name + "-login")
        c.cursor.return_value.description = [("schema",), ("table",), ("column",)]
    with patch.object(pyodbc, "connect", side_effect=[a, b]):
        asyncio.run(
            service.mcp.call_tool("compare_schema", {"database": "reader", "other": "integrated"})
        )
    final = audit_rows(tmp_path)[-1]
    assert final["principals"] == {"reader": "one", "integrated": "two"}
    assert final["logins"] == {"reader": "one-login", "integrated": "two-login"}
