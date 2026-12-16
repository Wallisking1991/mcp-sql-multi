"""Connection registry for the multi-database SQL Server MCP.

Targets are declared in `connections.json`. Passwords are never stored there;
each SQL-auth target names an environment variable (`password_env`) that holds
its password, loaded from `.env` or the process environment.

Supported `auth` values:
  sql                    - SQL login (UID/PWD)
  aad-broker             - Entra via Windows WAM broker; signs in once, then
                           silently reuses the OS-cached token on every later
                           start (no repeated prompts). Recommended for prod.
  aad-interactive        - Azure AD, browser sign-in every new process
  aad-integrated         - Azure AD, Windows single sign-on
  aad-service-principal  - Azure AD app (client id + secret env var)
"""

from __future__ import annotations

import json
import os
import pathlib
import struct

import pyodbc
from dotenv import load_dotenv

_HERE = pathlib.Path(__file__).parent
load_dotenv(_HERE / ".env")

DRIVER = "ODBC Driver 18 for SQL Server"
_CONFIG = json.loads((_HERE / "connections.json").read_text(encoding="utf-8"))
_POOL: dict[str, pyodbc.Connection] = {}

# ODBC attribute + scope for injecting an Entra access token into pyodbc.
_SQL_COPT_SS_ACCESS_TOKEN = 1256
_SQL_SCOPE = "https://database.windows.net/.default"
_BROKER_CRED = None  # cached azure-identity credential (holds the WAM cache)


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


def _broker_credential(cfg: dict):
    """Cached WAM-broker credential. The broker persists tokens at the OS level,
    so after the first sign-in later starts acquire tokens silently."""
    global _BROKER_CRED
    if _BROKER_CRED is None:
        import ctypes

        from azure.identity.broker import InteractiveBrowserBrokerCredential

        try:
            handle = ctypes.windll.kernel32.GetConsoleWindow()
        except Exception:
            handle = 0
        _BROKER_CRED = InteractiveBrowserBrokerCredential(
            tenant_id=cfg.get("tenant_id"),
            parent_window_handle=handle or 0,
            use_default_broker_account=True,
        )
    return _BROKER_CRED


def _access_token_struct(cfg: dict) -> bytes:
    token = _broker_credential(cfg).get_token(_SQL_SCOPE).token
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
        parts.append(f"PWD={os.environ[cfg['password_env']]}")
    elif auth == "aad-interactive":
        parts.append("Authentication=ActiveDirectoryInteractive")
    elif auth == "aad-integrated":
        parts.append("Authentication=ActiveDirectoryIntegrated")
    elif auth == "aad-service-principal":
        parts.append(f"UID={cfg['client_id']}")
        parts.append(f"PWD={os.environ[cfg['client_secret_env']]}")
        parts.append("Authentication=ActiveDirectoryServicePrincipal")
    else:
        raise ValueError(f"Unknown auth type '{auth}'.")
    return pyodbc.connect(";".join(parts) + ";", autocommit=True)


# --- dead-connection handling ---------------------------------------------
# The pool is long-lived (one MCP server process serves many queries over many
# hours) while a SQL Server connection is not: Azure SQL drops idle handles,
# and a handle can also be lost to a failover. pyodbc does not notice until you
# next use the connection, at which point every call fails with an 08S01
# "communication link failure" until the process restarts. So probe before
# handing a pooled handle out, and let callers retry a dropped query once.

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


def _close_quietly(conn: pyodbc.Connection) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _is_alive(conn: pyodbc.Connection) -> bool:
    """A pooled handle can look open locally long after the server dropped it,
    so only a real round-trip proves it is usable."""
    try:
        conn.cursor().execute("SELECT 1").fetchall()
        return True
    except Exception:
        return False


def discard_connection(name: str) -> None:
    """Drop a target's pooled handle so the next get_connection() reconnects."""
    conn = _POOL.pop(name, None)
    if conn is not None:
        _close_quietly(conn)


def get_connection(name: str) -> pyodbc.Connection:
    """Return a live (cached) connection for a named target, reconnecting if the
    pooled one has gone stale."""
    if name not in _CONFIG:
        raise ValueError(f"Unknown database '{name}'. Known targets: {list(_CONFIG)}")
    conn = _POOL.get(name)
    if conn is not None:
        if _is_alive(conn):
            return conn
        discard_connection(name)
    conn = _connect(_CONFIG[name])
    _POOL[name] = conn
    return conn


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
        }
        for n, c in _CONFIG.items()
    ]
