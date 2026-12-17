"""Connection registry for the multi-database SQL Server MCP.

Targets are declared in `connections.json`. Passwords are never stored there;
each SQL-auth target names an environment variable (`password_env`) that holds
its password, loaded from `.env` or the process environment.

Supported `auth` values:
  sql                    - SQL login (UID/PWD)
  aad-broker             - Entra via Windows WAM broker; signs in once, then
                           silently reuses the OS-cached token on every later
                           start (no repeated prompts). Recommended for prod.
  aad-interactive        - Azure AD, browser sign-in may recur per connection
  aad-integrated         - Azure AD, Windows single sign-on
  aad-service-principal  - Azure AD app (client id + secret env var)
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from functools import lru_cache
from threading import Event

import pyodbc
from dotenv import load_dotenv
from fastmcp.exceptions import ToolError

import activity

_HERE = pathlib.Path(__file__).parent
load_dotenv(_HERE / ".env")

DRIVER = "ODBC Driver 18 for SQL Server"
_AUTH_FIELDS = {
    "sql": ("user", "password_env"),
    "aad-broker": (),
    "aad-integrated": (),
    "aad-interactive": (),
    "aad-service-principal": ("client_id", "client_secret_env"),
}


def _unique(pairs: list[tuple]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate configuration key: {key}")
        obj[key] = value
    return obj


def _check_updates(name: str, cfg: dict) -> None:
    updates = cfg.get("updates", {})
    if not isinstance(updates, dict) or (updates and cfg.get("readonly", True)):
        raise ValueError(f"{name}: updates require a writable target and a mapping of actions")
    for action, spec in updates.items():
        if (
            not action.strip()
            or not isinstance(spec, dict)
            or spec.keys() != {"schema", "table", "key", "columns", "max_rows"}
        ):
            raise ValueError(f"{name}: invalid update action {action}")
        limit, cols = spec["max_rows"], spec["columns"]
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError(f"{name}: max_rows must be 1 to 100")
        if not isinstance(cols, list) or not cols or len(cols) > 100:
            raise ValueError(f"{name}: invalid columns")
        for field in (spec["schema"], spec["table"], spec["key"], *cols):
            if not isinstance(field, str) or not field.strip() or len(field) > 128 or "\0" in field:
                raise ValueError(f"{name}: invalid SQL identifier")
        if len({col.casefold() for col in [*cols, spec["key"]]}) != len(cols) + 1:
            raise ValueError(f"{name}: duplicate column or update of key column")


def server_dir(value: str) -> pathlib.PurePath:
    """Resolve syntax only. SQL Server owns the filesystem, not the MCP host."""
    return pathlib.PurePosixPath(value) if value.startswith("/") else pathlib.PureWindowsPath(value)


def _check_server_dir(name: str, key: str, path: str) -> None:
    if (
        not isinstance(path, str)
        or any(c in path for c in "\0\r\n")
        or not server_dir(path).is_absolute()
        or ".." in server_dir(path).parts
    ):
        raise ValueError(f"{name}: {key} must be an absolute SQL Server directory")


def _check_maintenance(name: str, cfg: dict) -> None:
    if "create_database" in cfg:
        create = cfg["create_database"]
        if (
            cfg.get("readonly", True)
            or not isinstance(create, dict)
            or create.keys() - {"data_dir"}
        ):
            raise ValueError(
                f"{name}: create_database requires a writable target and optional data_dir"
            )
        if "data_dir" in create:
            _check_server_dir(name, "data_dir", create["data_dir"])
    if "maintenance" not in cfg:
        return
    settings = cfg["maintenance"]
    if (
        cfg.get("readonly", True)
        or not isinstance(settings, dict)
        or "backup_dir" not in settings
        or settings.keys() - {"backup_dir", "restore_dir", "timeout_seconds"}
    ):
        raise ValueError(f"{name}: invalid maintenance settings for writable target")
    timeout = settings.get("timeout_seconds", 3600)
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError(f"{name}: invalid maintenance timeout")
    for key in ("backup_dir", "restore_dir"):
        if key in settings:
            _check_server_dir(name, key, settings[key])


def load_targets(path: pathlib.Path) -> dict[str, dict]:
    """Validate structure without opening a connection or requiring unrelated secrets."""
    targets = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(targets, dict) or not targets:
        raise ValueError("Expected a non-empty object of named SQL Server targets")
    for name, cfg in targets.items():
        if not name.strip() or name != name.strip() or not isinstance(cfg, dict):
            raise ValueError(f"Invalid target definition for '{name}'")
        auth = cfg.get("auth", "sql")
        if not isinstance(auth, str) or auth not in _AUTH_FIELDS:
            raise ValueError(f"{name}: invalid auth")
        required = ("server", "database", *_AUTH_FIELDS[auth])
        extra = cfg.keys() - {
            *required,
            "port",
            "auth",
            "trust_cert",
            "readonly",
            *({"tenant_id"} if auth == "aad-broker" else set()),
            "sql_mode",
            "updates",
            "maintenance",
            "create_database",
        }
        if extra:
            raise ValueError(f"{name}: unknown configuration fields {sorted(extra)}")
        if cfg.get("sql_mode", "direct") not in ("direct", "confirm", "tools_only"):
            raise ValueError(f"{name}: invalid sql_mode")
        if cfg.get("readonly", True) and "sql_mode" in cfg:
            raise ValueError(f"{name}: sql_mode is for writable targets only")
        _check_updates(name, cfg)
        _check_maintenance(name, cfg)
        for key in (*required, *(["tenant_id"] if "tenant_id" in cfg else [])):
            value = cfg.get(key)
            if (
                not isinstance(value, str)
                or not value.strip()
                or value != value.strip()
                or any(ch in value for ch in ";\r\n\0")
                or value.startswith("{")
            ):
                raise ValueError(f"{name}: missing or invalid {key}")
        port = cfg.get("port", 1433)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"{name}: invalid port")
        for key in ("readonly", "trust_cert"):
            if key in cfg and not isinstance(cfg[key], bool):
                raise ValueError(f"{name}: {key} must be true or false")
    return targets


def _secret(variable: str) -> str:
    secret = os.environ.get(variable)
    if not secret or "\0" in secret:
        raise ValueError(f"Missing or empty secret environment variable {variable}")
    if secret != secret.strip() or any(char in secret for char in ";{}\r\n"):
        return "{" + secret.replace("}", "}}") + "}"
    return secret


_CONFIG = load_targets(_HERE / "connections.json")
# No SQL session (catalog, options, temp objects, transaction) crosses a tool call.
# Set before the first connection/environment is allocated in this stdio server.
pyodbc.pooling = False

# ODBC attribute + scope for injecting an Entra access token into pyodbc.
_SQL_COPT_SS_ACCESS_TOKEN = 1256
_SQL_SCOPE = "https://database.windows.net/.default"


def _base_conn_str(cfg: dict) -> str:
    return (
        ";".join(
            [
                f"DRIVER={{{DRIVER}}}",
                f"SERVER={cfg['server']},{cfg.get('port', 1433)}",
                f"DATABASE={cfg['database']}",
                "Encrypt=yes",
                f"TrustServerCertificate={'yes' if cfg.get('trust_cert') else 'no'}",
                "Connection Timeout=30",
            ]
        )
        + ";"
    )


@lru_cache
def _broker_credential(tenant: str | None):
    """Never reuse a broker credential across tenants."""
    import ctypes

    from azure.identity.broker import InteractiveBrowserBrokerCredential

    try:
        handle = ctypes.windll.kernel32.GetConsoleWindow()
    except Exception:
        handle = 0
    return InteractiveBrowserBrokerCredential(
        tenant_id=tenant,
        parent_window_handle=handle or 0,
        use_default_broker_account=True,
    )


def _access_token_struct(cfg: dict) -> bytes:
    token = _broker_credential(cfg.get("tenant_id")).get_token(_SQL_SCOPE).token
    token_bytes = token.encode("utf-16-le")
    return struct.pack(f"<I{len(token_bytes)}s", len(token_bytes), token_bytes)


def _connect(cfg: dict) -> pyodbc.Connection:
    auth = cfg.get("auth", "sql")
    if auth == "aad-broker":
        # No Authentication/UID/PWD in the string when injecting a token.
        return pyodbc.connect(
            _base_conn_str(cfg),
            autocommit=True,
            attrs_before={_SQL_COPT_SS_ACCESS_TOKEN: _access_token_struct(cfg)},
        )

    parts = [_base_conn_str(cfg).rstrip(";")]
    if auth == "sql":
        parts.append(f"UID={cfg['user']}")
        parts.append(f"PWD={_secret(cfg['password_env'])}")
    elif auth == "aad-interactive":
        parts.append("Authentication=ActiveDirectoryInteractive")
    elif auth == "aad-integrated":
        parts.append("Authentication=ActiveDirectoryIntegrated")
    elif auth == "aad-service-principal":
        parts.append(f"UID={cfg['client_id']}")
        parts.append(f"PWD={_secret(cfg['client_secret_env'])}")
        parts.append("Authentication=ActiveDirectoryServicePrincipal")
    else:
        raise ValueError(f"Unknown auth type '{auth}'.")
    return pyodbc.connect(";".join(parts) + ";", autocommit=True)


# --- dead-connection handling ---------------------------------------------

_DEAD_SQLSTATES = frozenset(
    {
        "01002",  # disconnect error
        "08001",  # client unable to establish connection
        "08003",  # connection not open
        "08004",  # server rejected the connection
        "08007",  # connection failure during transaction
        "08S01",  # communication link failure
        "08S02",  # communication link changed
    }
)

_DEAD_MESSAGES = (
    "communication link failure",
    "connection is broken",
    "connection has been closed",
    "closed connection",  # pyodbc's own client-side check, carries no SQLSTATE
    "not connected",
)


def is_connection_dead(exc: BaseException) -> bool:
    """True if `exc` means the connection is gone rather than the query being bad.

    Timeouts (HYT00/HYT01) are deliberately excluded: a slow query is not a
    dead connection, and re-running it would only double the wait.
    """
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], str) and args[0] in _DEAD_SQLSTATES:
        return True
    text = str(exc).lower()
    return any(m in text for m in _DEAD_MESSAGES)


def target(name: str) -> dict:
    if name not in _CONFIG:
        raise ValueError(f"Unknown database '{name}'. Known targets: {list(_CONFIG)}")
    return _CONFIG[name]


def get_connection(name: str) -> pyodbc.Connection:
    """Open a private connection. The caller owns it and must close it."""
    return _connect(target(name))


class CommitUnknown(ToolError):
    """The driver could not confirm the commit. Reconcile before retrying."""


_cancel: ContextVar[Event | None] = ContextVar("cancel_sql", default=None)


async def run_in_thread(operation, *args):
    """Cancelling an asyncio waiter alone does not stop its ODBC worker."""
    stop = Event()
    token = _cancel.set(stop)
    try:
        return await asyncio.to_thread(operation, *args)
    except asyncio.CancelledError:
        stop.set()
        raise
    finally:
        _cancel.reset(token)


def check_cancelled() -> None:
    stop = _cancel.get()
    if stop is not None and stop.is_set():
        raise ToolError("Call cancelled before commit or nontransactional execution")


@contextmanager
def session(name: str, *, transaction: bool, timeout: int = 60) -> Iterator[pyodbc.Connection]:
    """A single owner for the connection and the complete transaction lifecycle."""
    cfg = target(name)
    conn = get_connection(name)
    try:
        conn.timeout = timeout
        if conn.getinfo(pyodbc.SQL_DATABASE_NAME) != cfg["database"]:
            raise ValueError("Connected database does not match the configured target")
        with closing(conn.execute("SELECT USER_NAME(), ORIGINAL_LOGIN()")) as identity:
            row = identity.fetchone()
            if row is None:
                raise ToolError("Cannot determine SQL Server execution identity")
            activity.identity(name, row[0], row[1])
        if transaction:
            conn.autocommit = False
            conn.execute("SET XACT_ABORT ON").close()
        try:
            yield conn
            if transaction and conn.getinfo(pyodbc.SQL_DATABASE_NAME) != cfg["database"]:
                raise ValueError("Database changed during the transaction")
            if transaction:
                check_cancelled()
        except BaseException as original:
            if transaction:
                try:
                    conn.rollback()
                except pyodbc.Error as exc:
                    activity.outcome("transaction", "unknown", rollback="unknown")
                    raise ToolError(
                        f"Rollback unconfirmed. Verify before retrying. Original error: {original}"
                    ) from exc
                activity.outcome("transaction", "rolled_back", rollback="confirmed")
            raise
        if transaction:
            try:
                conn.commit()
            except Exception as exc:
                activity.outcome("transaction", "unknown", commit="unknown")
                raise CommitUnknown(
                    "Commit outcome unknown. Verify the data before retrying."
                ) from exc
            activity.outcome("transaction", "committed", commit="confirmed")
    finally:
        with suppress(pyodbc.Error):
            conn.close()


def is_readonly(name: str) -> bool:
    return _CONFIG.get(name, {}).get("readonly", True)


def list_targets() -> list[dict]:
    return [
        {
            "name": n,
            "server": c["server"],
            "database": c["database"],
            "auth": c.get("auth", "sql"),
            "readonly": c.get("readonly", True),
            **({"sql_mode": c["sql_mode"]} if "sql_mode" in c else {}),
            **({"updates": c["updates"]} if c.get("updates") else {}),
            **({"create_database": True} if "create_database" in c else {}),
            **(
                {
                    "maintenance": ["backup", "verify"]
                    + (["restore_copy"] if "restore_dir" in c["maintenance"] else [])
                }
                if "maintenance" in c
                else {}
            ),
        }
        for n, c in _CONFIG.items()
    ]
