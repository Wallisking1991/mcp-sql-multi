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

MAX_ROWS = 1000  # cap rows returned to the client
QUERY_TIMEOUT = 60  # seconds

# --- read-only enforcement -------------------------------------------------
# This is a typo-catcher, NOT the security boundary. The real boundary is the
# permissions of the login behind each target: a read-only target should be
# backed by a db_datareader-only principal. Two layers, because a keyword
# blocklist alone is bypassable (SELECT ... INTO, bare `sp_` calls, keywords
# assembled at runtime).

_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# Matches whole quoted literals, including '' escapes, so a keyword appearing
# in DATA never trips the guard.
_STRING_RE = re.compile(r"'(?:''|[^'])*'", re.S)

# Layer 1 - statements and vectors that mutate, escalate, lock or exfiltrate.
# INTO catches `SELECT ... INTO t`; sp_/xp_ catches procedures invoked as the
# first statement of a batch, which needs no EXEC keyword.
WRITE_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|MERGE|CREATE|GRANT|REVOKE|DENY"
    r"|EXEC|EXECUTE|INTO|BULK|OPENROWSET|OPENDATASOURCE|OPENQUERY|WAITFOR"
    r"|BACKUP|RESTORE|RECONFIGURE|SHUTDOWN|KILL"
    r"|TABLOCK|TABLOCKX|UPDLOCK|XLOCK)\b"
    r"|\b(?:sp|xp)_\w+",
    re.IGNORECASE,
)

# Layer 2 - on a read-only target every statement must OPEN with a read verb,
# so anything unanticipated is refused rather than allowed by omission.
READ_START_RE = re.compile(r"^(SELECT|WITH|DECLARE|SET|PRINT)\b", re.IGNORECASE)


def _readonly_violation(sql: str) -> str | None:
    """Return why `sql` may not run on a read-only target, or None if it may."""
    # Strip comments, then blank out literal contents while keeping the quotes,
    # so a ';' inside a string can't fake a statement boundary below.
    scrubbed = _STRING_RE.sub("''", _COMMENT_RE.sub(" ", sql))

    hit = WRITE_RE.search(scrubbed)
    if hit:
        return f"it contains '{hit.group(0)}'"

    for stmt in scrubbed.split(";"):
        stmt = stmt.strip()
        if stmt and not READ_START_RE.match(stmt):
            return (
                f"a statement does not begin with a read keyword "
                f"(SELECT/WITH/DECLARE/SET/PRINT): '{stmt[:60]}'"
            )
    return None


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

    On targets flagged read-only, anything other than a plain read is refused.
    """
    if db.is_readonly(database):
        reason = _readonly_violation(sql)
        if reason:
            return (
                f"Refused: target '{database}' is read-only and this query is not "
                f"a plain read - {reason}."
            )
    return _run(database, sql)


def _is_replayable(database: str, sql: str) -> bool:
    """Whether re-running `sql` is safe after a dropped connection.

    Only if it cannot have written anything: with autocommit on, a write whose
    commit succeeded but whose acknowledgement was lost to the drop would be
    applied a second time on retry. Reads carry no such hazard.
    """
    return db.is_readonly(database) or _readonly_violation(sql) is None


def _run(database: str, sql: str, params: list | None = None) -> str:
    try:
        return _execute(database, sql, params)
    except Exception as exc:  # surface DB errors to the client as text
        # get_connection() probes before handing a handle over, but the
        # connection can still die between that probe and this query, or
        # mid-query. Retry once on a drop - never on a timeout, and never on a
        # statement that may already have committed.
        if db.is_connection_dead(exc) and _is_replayable(database, sql):
            db.discard_connection(database)
            try:
                return _execute(database, sql, params)
            except Exception as retry_exc:
                return f"Error against '{database}' (after reconnect): {retry_exc}"
        return f"Error against '{database}': {exc}"


def _execute(database: str, sql: str, params: list | None = None) -> str:
    conn = db.get_connection(database)
    conn.timeout = QUERY_TIMEOUT
    cur = conn.cursor()
    cur.execute(sql, params or [])
    if cur.description is None:
        return f"OK ({cur.rowcount} rows affected)."
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, row, strict=False)) for row in cur.fetchmany(MAX_ROWS)]
    # Silent truncation invites wrong conclusions (a total computed from a
    # clipped result is simply wrong), so say so explicitly.
    truncated = len(rows) == MAX_ROWS and cur.fetchone() is not None
    payload = json.dumps(rows, indent=2, default=str)
    if truncated:
        return (
            f"WARNING: truncated at {MAX_ROWS} rows - MORE ROWS EXIST. Do not "
            "total or summarise this result; re-run with GROUP BY, an "
            "aggregate, or TOP/OFFSET-FETCH paging.\n" + payload
        )
    return payload


if __name__ == "__main__":
    mcp.run()
