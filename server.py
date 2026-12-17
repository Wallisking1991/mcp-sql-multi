"""mcp-sql-multi - one MCP server fronting several SQL Server databases.

Each tool takes a `database` argument naming a target from connections.json.
Use `list_databases` first to discover the available targets.

Run standalone:  python server.py
"""

from __future__ import annotations

import json
import re
from contextlib import closing

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp_types import InputRequiredResult

import activity
import changes
import db
import maintenance
import reports

mcp = FastMCP("mcp-sql-multi", middleware=[activity.Audit()])
mcp.tool(changes.update_rows)
mcp.tool(reports.compare_schema)
mcp.tool(maintenance.create_database)
mcp.tool(maintenance.start_maintenance)
mcp.tool(maintenance.maintenance_status)


@mcp.tool()
def inspect_database(database: str, report: reports.Report = "health") -> str:
    """Read health, index usage, missing-index hints, active requests or cached CPU stats.

    DMV results depend on SQL permissions and cache history. No schema changes are made.
    """
    return _run(database, reports.QUERIES[report])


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

# An accidental USE or COMMIT conflicts with per-call transaction ownership.
# Ignore lexical occurrences in quoted data, identifiers and comments.
_QUOTED = re.compile(
    r"""'(?:''|[^'])*'|"(?:""|[^"])*"|\[(?:\]\]|[^\]])*\]|--[^\n]*|/\*.*?\*/""", re.S
)
_CONTROL = re.compile(
    r"\b(?:USE|COMMIT|ROLLBACK|SET\s+IMPLICIT_TRANSACTIONS|"
    r"BEGIN\s+(?:DISTRIBUTED\s+)?TRAN(?:SACTION)?)\b",
    re.I,
)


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
async def run_query(database: str, sql: str, ctx: Context) -> str | InputRequiredResult:
    """Execute one batch on an alias. Up to 1000 rows total, ordered results.

    Writable aliases use one managed transaction. Do not send USE, GO or transaction control.
    Some aliases require client confirmation or only allow dedicated tools.
    """
    if db.is_readonly(database):
        reason = _readonly_violation(sql)
        if reason:
            raise ToolError(
                f"Refused: target '{database}' is read-only and this query is not "
                f"a plain read - {reason}."
            )
    else:
        cfg = db.target(database)
        mode = cfg.get("sql_mode", "direct")
        if mode == "tools_only":
            raise ToolError("Refused: this target only allows dedicated tools.")
        statements = _QUOTED.sub(" ", sql)
        if re.match(r"\s*CREATE\s+DATABASE\b", statements, re.I):
            raise ToolError("Refused: use the dedicated create_database tool for this operation.")
        if _CONTROL.search(statements):
            raise ToolError(
                "Database selection and transactions are managed per call. Use the target alias."
            )
        if mode == "confirm":
            pending = await activity.confirm(ctx, database, cfg, "SQL batch\n" + sql)
            if pending is not None:
                return pending
    return await db.run_in_thread(_run, database, sql)


def _run(database: str, sql: str, params: list | None = None) -> str:
    readonly = db.is_readonly(database)
    for attempt in range(2):
        try:
            with db.session(database, transaction=not readonly, timeout=QUERY_TIMEOUT) as conn:
                with closing(conn.cursor()) as cur:
                    cur.execute(sql, params or [])
                    return _results(cur)
        except Exception as exc:
            # Never infer that replaying arbitrary SQL on a writer is safe.
            if readonly and not attempt and db.is_connection_dead(exc):
                continue
            retry = " (after reconnect)" if attempt else ""
            raise ToolError(f"Error against '{database}'{retry}: {exc}") from exc
    raise AssertionError("Unreachable")


def _columns(description) -> list[str]:
    names = [d[0] or f"column_{i}" for i, d in enumerate(description, 1)]
    reserved, used = set(names), set()
    for i, name in enumerate(names):
        if name in used:
            suffix = 2
            while f"{name}_{suffix}" in reserved or f"{name}_{suffix}" in used:
                suffix += 1
            names[i] = f"{name}_{suffix}"
        used.add(names[i])
    return names


def _results(cur) -> str:
    """Consume all results BEFORE commit, including deferred ODBC errors."""
    parts: list[dict] = []
    remaining = MAX_ROWS
    while True:
        if cur.description is None:
            if cur.rowcount >= 0:
                parts.append({"rows_affected": cur.rowcount})
        else:
            cols = _columns(cur.description)
            batch = cur.fetchmany(remaining + 1)
            rows = [dict(zip(cols, row, strict=True)) for row in batch[:remaining]]
            parts.append({"rows": rows, "truncated": len(batch) > remaining})
            remaining -= len(rows)
        if not cur.nextset():
            break
    if not parts:
        return "OK (row count unavailable)."
    activity.record(row_counts=[part["rows_affected"] for part in parts if "rows_affected" in part])
    if len(parts) > 1:
        return json.dumps({"results": parts}, indent=2, default=str)
    part = parts[0]
    if "rows_affected" in part:
        return f"OK ({part['rows_affected']} rows affected)."
    payload = json.dumps(part["rows"], indent=2, default=str)
    if part["truncated"]:
        return (
            f"WARNING: truncated at {MAX_ROWS} rows - MORE ROWS EXIST. Do not "
            "total or summarise this result; re-run with GROUP BY, an "
            "aggregate, or TOP/OFFSET-FETCH paging.\n" + payload
        )
    return payload


if __name__ == "__main__":
    mcp.run()
