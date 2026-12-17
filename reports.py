"""Read-only SQL Server diagnostics and column-level schema comparison."""

import json
from contextlib import closing
from typing import Literal

from fastmcp.exceptions import ToolError

import activity
import db

Report = Literal["health", "indexes", "missing_indexes", "requests", "expensive_queries"]

QUERIES = {
    "health": """
        SELECT @@SERVERNAME AS server_name, DB_NAME() AS database_name,
               ORIGINAL_LOGIN() AS login_name, d.state_desc AS state,
               d.recovery_model_desc AS recovery_model, d.is_read_only,
               d.compatibility_level, CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50)) AS version,
               (SELECT SUM(CONVERT(bigint,size))/128.0 FROM sys.database_files) AS size_mb
        FROM sys.databases d WHERE d.database_id=DB_ID()""",
    "indexes": """
        SELECT SCHEMA_NAME(t.schema_id) AS schema_name, t.name AS table_name,
               i.name AS index_name, i.type_desc, i.is_unique, i.is_disabled,
               u.user_seeks, u.user_scans, u.user_lookups, u.user_updates
        FROM sys.tables t JOIN sys.indexes i ON i.object_id=t.object_id
        LEFT JOIN sys.dm_db_index_usage_stats u
          ON u.database_id=DB_ID() AND u.object_id=i.object_id AND u.index_id=i.index_id
        WHERE i.index_id>0 AND i.is_hypothetical=0
        ORDER BY schema_name, table_name, i.index_id""",
    "missing_indexes": """
        SELECT TOP (50) d.statement AS object_name, d.equality_columns, d.inequality_columns,
               d.included_columns, s.user_seeks, s.user_scans, s.avg_user_impact
        FROM sys.dm_db_missing_index_details d
        JOIN sys.dm_db_missing_index_groups g ON d.index_handle=g.index_handle
        JOIN sys.dm_db_missing_index_group_stats s ON g.index_group_handle=s.group_handle
        WHERE d.database_id=DB_ID()
        ORDER BY (s.user_seeks+s.user_scans)*s.avg_total_user_cost*s.avg_user_impact DESC""",
    "requests": """
        SELECT session_id, status, command, blocking_session_id, wait_type,
               wait_time AS wait_ms, cpu_time AS cpu_ms, total_elapsed_time AS elapsed_ms,
               logical_reads, writes, percent_complete, estimated_completion_time AS remaining_ms
        FROM sys.dm_exec_requests
        WHERE database_id=DB_ID() AND session_id<>@@SPID ORDER BY total_elapsed_time DESC""",
    "expensive_queries": """
        SELECT TOP (25) CONVERT(varchar(18),q.query_hash,1) AS query_hash,
               q.execution_count, q.total_worker_time/1000 AS total_cpu_ms,
               q.total_elapsed_time/1000 AS total_elapsed_ms, q.total_logical_reads,
               q.last_execution_time
        FROM sys.dm_exec_query_stats q
        CROSS APPLY sys.dm_exec_plan_attributes(q.plan_handle) a
        WHERE a.attribute='dbid' AND CONVERT(int,a.value)=DB_ID()
        ORDER BY q.total_worker_time DESC""",
}


def _columns(database: str, schema: str | None) -> dict:
    sql = """
        SELECT TOP (50001) TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION,
          DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE,
          DATETIME_PRECISION, IS_NULLABLE, COLUMN_DEFAULT, COLLATION_NAME
        FROM INFORMATION_SCHEMA.COLUMNS"""
    if schema is not None:
        sql += " WHERE TABLE_SCHEMA=?"
    with db.session(database, transaction=False) as conn, closing(conn.cursor()) as cur:
        cur.execute(sql, [schema] if schema is not None else [])
        fields = [field[0] for field in cur.description][3:]
        columns = {tuple(row[:3]): dict(zip(fields, row[3:], strict=True)) for row in cur}
    if len(columns) > 50000:
        raise ToolError("Too many visible columns to compare. Narrow the schema.")
    return columns


def compare_schema(database: str, other: str, schema: str | None = None) -> str:
    """Compare visible table/view columns by schema, object and column name across two aliases.

    Does not compare data, indexes, permissions, constraints or module definitions.
    """
    activity.record(other=other)
    left, right = _columns(database, schema), _columns(other, schema)
    changes = []
    for key in sorted(left.keys() | right.keys()):
        if left.get(key) == right.get(key):
            continue
        difference = "changed"
        if key not in left:
            difference = "only_in_other"
        elif key not in right:
            difference = "only_in_database"
        changes.append(
            {
                "schema": key[0],
                "object": key[1],
                "column": key[2],
                "difference": difference,
                "database": left.get(key),
                "other": right.get(key),
            }
        )
    return json.dumps(
        {
            "database": database,
            "other": other,
            "total": len(changes),
            "truncated": len(changes) > 1000,
            "changes": changes[:1000],
        },
        default=str,
    )
