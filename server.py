"""mcp-sql-multi - one MCP server fronting several SQL Server databases.

Each tool takes a `database` argument naming a target from connections.json.
Use `list_databases` first to discover the available targets.

Run standalone:  python server.py
"""
from __future__ import annotations

import json
import re

from fastmcp import FastMCP

import db

mcp = FastMCP("mcp-sql-multi")

# Statements that mutate data or schema; blocked on read-only targets.
WRITE_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|REVOKE|EXEC|EXECUTE)\b",
    re.IGNORECASE,
)
MAX_ROWS = 1000        # cap rows returned to the client
QUERY_TIMEOUT = 60     # seconds


@mcp.tool()
def list_databases() -> str:
    """List the SQL Server targets this server can connect to (name, server, database, read-only flag)."""
    return json.dumps(db.list_targets(), indent=2)


@mcp.tool()
def list_tables(database: str, schema: str | None = None) -> str:
    """List base tables in a database, optionally filtered to a single schema."""
    sql = (
        "SELECT TABLE_SCHEMA, TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_TYPE = 'BASE TABLE'"
    )
    params: list = []
    if schema:
        sql += " AND TABLE_SCHEMA = ?"
        params.append(schema)
    sql += " ORDER BY TABLE_SCHEMA, TABLE_NAME"
    return _run(database, sql, params)


@mcp.tool()
def describe_table(database: str, schema: str, table: str) -> str:
    """Return the columns, data types, lengths and nullability for a table."""
    sql = (
        "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE "
        "FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? "
        "ORDER BY ORDINAL_POSITION"
    )
    return _run(database, sql, [schema, table])


@mcp.tool()
def run_query(database: str, sql: str) -> str:
    """Run a SQL query against a named database and return up to 1000 rows as JSON.

    On targets flagged read-only, write/DDL statements are refused.
    """
    if db.is_readonly(database) and WRITE_RE.search(sql):
        return (
            f"Refused: target '{database}' is read-only and the query appears to "
            "modify data or schema."
        )
    return _run(database, sql)


def _run(database: str, sql: str, params: list | None = None) -> str:
    try:
        conn = db.get_connection(database)
        conn.timeout = QUERY_TIMEOUT
        cur = conn.cursor()
        cur.execute(sql, params or [])
        if cur.description is None:
            return f"OK ({cur.rowcount} rows affected)."
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchmany(MAX_ROWS)]
        return json.dumps(rows, indent=2, default=str)
    except Exception as exc:  # surface DB errors to the client as text
        return f"Error against '{database}': {exc}"


if __name__ == "__main__":
    mcp.run()
