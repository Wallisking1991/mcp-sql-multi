"""Opt-in SQL Server database creation, backups and recovery into a new database."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from threading import Lock
from typing import Literal
from uuid import uuid4

import pyodbc
from fastmcp import Context
from fastmcp.exceptions import ToolError
from mcp_types import InputRequiredResult

import activity
import db

_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sql-maintenance")
_lock = Lock()
_jobs: dict[str, dict] = {}


def _literal(value: str) -> str:
    return "N'" + value.replace("'", "''") + "'"


def _execute(cur, sql: str) -> None:
    cur.execute(sql)
    while cur.nextset():
        pass  # BACKUP/RESTORE may deliver errors after the first message.


def _valid_name(name: str, cfg: dict) -> bool:
    return bool(re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,63}", name)) and name.casefold() not in {
        cfg["database"].casefold(),
        "master",
        "model",
        "tempdb",
        "msdb",
    }


def _require_new(cur, destination: str) -> None:
    if cur.execute("SELECT DB_ID(?)", destination).fetchval() is not None:
        raise ToolError("Destination already exists. Choose a new database name.")


def _require_online(cur, destination: str) -> None:
    state = cur.execute("SELECT state_desc FROM sys.databases WHERE name=?", destination).fetchval()
    if state != "ONLINE":
        raise ToolError("Database is not ONLINE. Check the server before retrying.")


def _create(database: str, name: str, folder: str | None) -> str:
    statement = f"CREATE DATABASE [{name}]"
    if folder:
        stem = "mcp_" + uuid4().hex
        data = _literal(str(db.server_dir(folder) / f"{stem}.mdf"))
        log = _literal(str(db.server_dir(folder) / f"{stem}.ldf"))
        statement += (
            f" ON (NAME=N'{name}', FILENAME={data}) LOG ON (NAME=N'{name}_log', FILENAME={log})"
        )
    status = "failed"
    try:
        with db.session(database, transaction=False) as conn, closing(conn.cursor()) as cur:
            _require_new(cur, name)
            db.check_cancelled()
            status = "unknown"
            try:
                _execute(cur, statement)
                _require_online(cur, name)
            except Exception as exc:
                raise ToolError(
                    f"Database creation unconfirmed. Check SQL Server before retrying. {exc}"
                ) from exc
            status = "succeeded"
            return json.dumps({"name": name, "state": "ONLINE"})
    finally:
        activity.outcome("autocommit", status)


async def create_database(database: str, name: str, ctx: Context) -> str | InputRequiredResult:
    """Create a new SQL Server database after confirmation. Use an enabled alias.

    Use 1-64 ASCII letters, digits or underscores starting with a letter. The new
    database must be configured separately before it becomes an MCP target.
    """
    cfg = db.target(database)
    if db.is_readonly(database) or "create_database" not in cfg:
        raise ToolError("Refused: database creation is disabled on this target.")
    if not _valid_name(name, cfg):
        raise ToolError("Refused: supply a valid new database name.")
    folder = cfg["create_database"].get("data_dir")
    pending = await activity.confirm(
        ctx, database, cfg, f"Create database [{name}]\nFiles: {folder or 'SQL Server defaults'}"
    )
    if pending is not None:
        return pending
    return await db.run_in_thread(_create, database, name, folder)


def _restore(cur, disk, destination, folder, job_id):
    _require_new(cur, destination)
    files = cur.execute(f"RESTORE FILELISTONLY FROM DISK={disk}").fetchall()
    moves = []
    for i, file in enumerate(files):
        if file.Type not in ("D", "L"):
            raise ValueError("Only ordinary data and log files are supported")
        ext = "ldf" if file.Type == "L" else "mdf" if i == 0 else "ndf"
        path = db.server_dir(folder) / f"mcp_{job_id}_{i}.{ext}"
        moves.append(f"MOVE {_literal(file.LogicalName)} TO {_literal(str(path))}")
    if not moves:
        raise ValueError("No files in backup")
    # Never issue REPLACE, restore in place or reuse original physical paths.
    _execute(
        cur, f"RESTORE DATABASE [{destination}] FROM DISK={disk} WITH CHECKSUM, " + ", ".join(moves)
    )
    _require_online(cur, destination)


def _run(job_id: str, audit: dict) -> None:
    def update(**fields):
        with _lock:
            _jobs[job_id].update(fields)

    with _lock:
        job = dict(_jobs[job_id])
    alias, operation = job["database"], job["operation"]
    cfg = db.target(alias)
    settings = cfg["maintenance"]
    path = db.server_dir(settings["backup_dir"]) / f"mcp_{job['backup_id']}.bak"
    disk = _literal(str(path))
    status = "failed"
    update(status="running", phase="connect")
    try:
        with (
            activity.scope(audit),
            db.session(
                alias, transaction=False, timeout=settings.get("timeout_seconds", 3600)
            ) as conn,
            closing(conn.cursor()) as cur,
        ):
            update(session_id=cur.execute("SELECT @@SPID").fetchval())
            if operation == "backup":
                update(phase="backup")
                source = cfg["database"].replace("]", "]]")
                _execute(
                    cur,
                    f"BACKUP DATABASE [{source}] TO DISK={disk} WITH COPY_ONLY, CHECKSUM, NOINIT",
                )
            update(phase="verify")
            headers = cur.execute(f"RESTORE HEADERONLY FROM DISK={disk}").fetchall()
            if (
                len(headers) != 1
                or headers[0].BackupType != 1
                or headers[0].DatabaseName != cfg["database"]
                or not headers[0].HasBackupChecksums
            ):
                raise ValueError("Expected one checksummed full backup of the configured database")
            _execute(cur, f"RESTORE VERIFYONLY FROM DISK={disk} WITH CHECKSUM")
            update(verified=True)
            if operation == "restore_copy":
                update(phase="restore")
                _restore(cur, disk, job["restore_as"], settings["restore_dir"], job_id)
        status = "succeeded"
    except Exception as exc:
        if db.is_connection_dead(exc) or (
            isinstance(exc, pyodbc.Error) and exc.args and exc.args[0] in ("HYT00", "HYT01")
        ):
            status = "unknown"
        update(error=str(exc))
    finally:
        activity.finish(audit, status)
        update(status=status, finished_at=datetime.now(UTC).isoformat())


async def start_maintenance(
    database: str,
    operation: Literal["backup", "verify", "restore_copy"],
    ctx: Context,
    backup_id: str | None = None,
    restore_as: str | None = None,
) -> str | InputRequiredResult:
    """Start a confirmed SQL Server backup, verification or restore to a NEW name.

    Use the backup_id from a successful backup for verify/restore_copy. Supply restore_as
    only for restore_copy. Poll maintenance_status with job_id until terminal status.
    """
    cfg = db.target(database)
    settings = cfg.get("maintenance")
    if db.is_readonly(database) or not settings:
        raise ToolError("Refused: maintenance is disabled on this target.")
    if operation == "backup":
        if backup_id is not None:
            raise ToolError("Refused: backups always use a new ID.")
    elif not backup_id or not re.fullmatch("[a-f0-9]{32}", backup_id):
        raise ToolError("Refused: provide a valid backup_id.")
    if operation == "restore_copy":
        if "restore_dir" not in settings or not restore_as or not _valid_name(restore_as, cfg):
            raise ToolError("Refused: configure restore_dir and supply a new database name.")
    elif restore_as is not None:
        raise ToolError("Refused: restore_as only applies to restore_copy.")
    details = {"operation": operation, "backup_id": backup_id, "restore_as": restore_as}
    pending = await activity.confirm(
        ctx, database, cfg, "Maintenance\n" + json.dumps({**details, **settings})
    )
    if pending is not None:
        return pending
    job_id = uuid4().hex
    task = {
        **details,
        "database": database,
        "job_id": job_id,
        "backup_id": backup_id or uuid4().hex,
        "started_at": datetime.now(UTC).isoformat(),
        "status": "queued",
    }
    with _lock:
        active = [j for j in _jobs.values() if j["status"] in ("queued", "running")]
        if len(active) >= 2 or any(j["database"] == database for j in active):
            raise ToolError("Maintenance busy. Wait for an active job to finish.")
        if len(_jobs) >= 100:
            oldest = next(k for k, j in _jobs.items() if "finished_at" in j)
            del _jobs[oldest]
        _jobs[job_id] = dict(task)
        _workers.submit(_run, job_id, activity.job_context(job_id))
    activity.record(job_id=job_id)
    return json.dumps(task)


def maintenance_status(database: str, job_id: str) -> str:
    """Read an in-process maintenance job. Check status, phase and error before proceeding."""
    with _lock:
        job = _jobs.get(job_id)
        if not job or job["database"] != database:
            raise ToolError("Unknown job for this database and server process.")
        return json.dumps(job)
