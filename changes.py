"""Bounded updates by a configured key. No SQL fragments come from the caller."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import closing
from datetime import date, datetime, time
from decimal import Decimal, DecimalException, Inexact, localcontext

from fastmcp import Context
from fastmcp.exceptions import ToolError
from mcp_types import InputRequiredResult

import activity
import db


def _quote(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _inspect_table(cur, table, columns, values):
    """Check the actual table, including changes made while the operator reviewed it."""
    rows = cur.execute(
        """
        SELECT t.object_id, t.create_date, c.name, TYPE_NAME(c.system_type_id) AS sql_type,
               c.precision, c.scale, c.max_length, c.is_computed,
               HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DEFINITION') AS view_db,
               CASE WHEN EXISTS (
                   SELECT 1 FROM sys.triggers tr
                   JOIN sys.trigger_events ev ON ev.object_id=tr.object_id
                   WHERE tr.parent_id=t.object_id AND tr.is_disabled=0 AND ev.type_desc='UPDATE'
               ) THEN 1 ELSE 0 END AS has_trigger,
               CASE WHEN EXISTS (
                   SELECT 1 FROM sys.foreign_key_columns fc
                   JOIN sys.foreign_keys fk ON fk.object_id=fc.constraint_object_id
                   WHERE fc.referenced_object_id=t.object_id AND fc.referenced_column_id=c.column_id
                     AND fk.is_disabled=0 AND fk.update_referential_action<>0
               ) THEN 1 ELSE 0 END AS cascades,
               CASE WHEN EXISTS (
                   SELECT 1 FROM sys.indexes i JOIN sys.index_columns ic
                     ON ic.object_id=i.object_id AND ic.index_id=i.index_id
                   WHERE i.object_id=t.object_id AND i.is_unique=1
                     AND ic.key_ordinal>0 AND ic.column_id=c.column_id
               ) THEN 1 ELSE 0 END AS unique_key
        FROM sys.tables t JOIN sys.columns c ON c.object_id=t.object_id
        WHERE t.object_id=OBJECT_ID(?, 'U') AND t.is_ms_shipped=0
        """,
        table,
    ).fetchall()
    fields = {r.name: r for r in rows}
    if not set(columns) <= fields.keys():
        raise ToolError("Refused: use a visible base table and exact column names.")
    if rows[0].has_trigger:
        raise ToolError("Refused: an enabled UPDATE trigger could change additional rows.")
    for field in rows:
        if field.name not in values and not field.is_computed:
            continue
        if field.cascades:
            raise ToolError("Refused: foreign key update could cascade to other rows.")
        # A child table can be invisible to this login. A non-key column cannot
        # be referenced. For a candidate key require cross-table visibility.
        if field.unique_key and field.view_db != 1:
            raise ToolError("Refused: cannot rule out cascades without database VIEW DEFINITION.")
    return fields


def _typed_value(column, value):
    """Use the same lossless representation for binding and read-back."""
    if value is None:
        return None
    kind = column.sql_type
    try:
        if kind in ("decimal", "numeric", "money", "smallmoney"):
            # Interpret the JSON spelling, never the float's binary expansion.
            number = Decimal(str(value))
            if not number.is_finite():
                raise ValueError
            with localcontext() as ctx:
                ctx.prec = column.precision
                ctx.traps[Inexact] = True
                return number.quantize(Decimal(1).scaleb(-column.scale))
        if kind == "date":
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            return date.fromisoformat(value)
        if kind in ("datetime2", "datetime", "smalldatetime", "time"):
            # ODBC datetime has microsecond resolution. Reject rather than truncate.
            if not isinstance(value, str):
                raise ValueError
            prefix = "" if kind == "time" else r"\d{4}-\d{2}-\d{2}[T ]"
            match = re.fullmatch(prefix + r"\d{2}:\d{2}(?::\d{2}(?:\.(\d+))?)?", value)
            if not match or len((match[1] or "").rstrip("0")) > min(column.scale, 6):
                raise ValueError
            return time.fromisoformat(value) if kind == "time" else datetime.fromisoformat(value)
    except (ValueError, DecimalException) as exc:
        raise ToolError(f"Refused: invalid or inexact {kind} for {column.name}.") from exc
    return value


def _change(database, action, keys, values, expected=None):
    cfg = db.target(database)
    spec = cfg.get("updates", {}).get(action)
    if not spec or db.is_readonly(database):
        raise ToolError("Refused: no such update action on this target.")
    if not 1 <= len(keys) <= spec["max_rows"] or len(set(keys)) != len(keys):
        raise ToolError("Refused: missing, duplicate or too many keys.")
    if not values or not set(values).issubset(spec["columns"]):
        raise ToolError("Refused: choose only columns configured for this action.")
    key = spec["key"]
    columns = [key, *spec["columns"]]
    table = _quote(spec["schema"]) + "." + _quote(spec["table"])
    predicate = f"{_quote(key)} IN ({','.join('?' for _ in keys)})"
    lock = "WITH (UPDLOCK, HOLDLOCK)" if expected else ""
    select = (
        f"SELECT TOP ({len(keys) + 1}) {','.join(map(_quote, columns))} "
        f"FROM {table} {lock} WHERE {predicate} ORDER BY {_quote(key)}"
    )

    def read(cur):
        rows = [dict(zip(columns, r, strict=True)) for r in cur.execute(select, keys).fetchall()]
        if len(rows) != len(keys) or {row[key] for row in rows} != set(keys):
            raise ToolError("Refused: target keys changed, are not unique or have the wrong type.")
        return rows

    with (
        db.session(database, transaction=expected is not None) as conn,
        closing(conn.cursor()) as cur,
    ):
        # On apply the update/range locks also prevent concurrent table DDL
        # between the second metadata check and the actual UPDATE.
        before = read(cur)
        fields = _inspect_table(cur, table, columns, values)
        typed = {name: _typed_value(fields[name], value) for name, value in values.items()}
        plan = {
            "database": database,
            "action": action,
            "table": table,
            "key": key,
            "before": before,
            "values": values,
        }
        shape = [tuple(fields[name][:8]) for name in columns]
        digest = activity.fingerprint([plan, shape])
        if expected is None:
            return {**plan, "preview_id": digest}
        if digest != expected:
            raise ToolError("Refused: preview changed while waiting for approval. Preview again.")
        assignments = ", ".join(f"{_quote(col)}=?" for col in values)
        # ODBC SQL_TIME parameters discard fractions. ISO strings preserve them
        # while the read-back still compares typed time objects.
        params = [v.isoformat() if isinstance(v, time) else v for v in typed.values()]
        cur.execute(
            f"UPDATE {table} SET {assignments} OUTPUT INSERTED.{_quote(key)} WHERE {predicate}",
            [*params, *keys],
        )
        # OUTPUT without INTO also makes SQL Server reject enabled UPDATE triggers.
        touched = [row[0] for row in cur.fetchmany(len(keys) + 1)]
        while cur.nextset():
            pass  # Surface trigger and other deferred errors before verification.
        after = read(cur)
        if (
            len(touched) != len(keys)
            or set(touched) != set(keys)
            or any(
                new[col] != typed.get(col, old[col])
                for old, new in zip(before, after, strict=True)
                for col in columns
            )
        ):
            raise ToolError("Update verification failed. The transaction will be rolled back.")
        count = len(touched)
        activity.record(row_counts=[count])
        return {"rows_affected": count, "after": after}


async def update_rows(
    database: str,
    action: str,
    keys: list[int | str],
    values: dict[str, int | str | float | bool | None],
    ctx: Context,
    preview_id: str | None = None,
) -> str | InputRequiredResult:
    """Preview an allowed update by exact keys. Repeat with preview_id for client confirmation.

    See list_databases for actions, key, columns and row limits. Use the actual key type.
    Approval never holds a database lock. Changes to the preview invalidate the request.
    """
    plan = await asyncio.to_thread(_change, database, action, keys, values)
    if preview_id is None:
        return json.dumps(plan, default=str)
    if preview_id != plan["preview_id"]:
        raise ToolError("Refused: preview changed. Preview again.")
    pending = await activity.confirm(
        ctx,
        database,
        db.target(database),
        "Update rows\n" + json.dumps(plan, ensure_ascii=False, sort_keys=True, default=str),
    )
    if pending is not None:
        return pending
    result = await db.run_in_thread(_change, database, action, keys, values, preview_id)
    return json.dumps(result, default=str)
