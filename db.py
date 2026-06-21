"""Connection registry for the multi-database SQL Server MCP.

Targets are declared in `connections.json`. Passwords are never stored there;
each SQL-auth target names an environment variable (`password_env`) that holds
its password, loaded from `.env` or the process environment.

Supported `auth` values:
  sql                    - SQL login (UID/PWD)
  aad-interactive        - Azure AD, browser sign-in (e.g. Synapse)
  aad-integrated         - Azure AD, Windows single sign-on
  aad-service-principal  - Azure AD app (client id + secret env var)
"""
from __future__ import annotations

import json
import os
import pathlib

import pyodbc
from dotenv import load_dotenv

_HERE = pathlib.Path(__file__).parent
load_dotenv(_HERE / ".env")

DRIVER = "ODBC Driver 18 for SQL Server"
_CONFIG = json.loads((_HERE / "connections.json").read_text(encoding="utf-8"))
_POOL: dict[str, pyodbc.Connection] = {}


def _build_conn_str(cfg: dict) -> str:
    parts = [
        f"DRIVER={{{DRIVER}}}",
        f"SERVER={cfg['server']},{cfg.get('port', 1433)}",
        f"DATABASE={cfg['database']}",
        "Encrypt=yes",
        f"TrustServerCertificate={'yes' if cfg.get('trust_cert') else 'no'}",
        "Connection Timeout=30",
    ]
    auth = cfg.get("auth", "sql")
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
    return ";".join(parts) + ";"


def get_connection(name: str) -> pyodbc.Connection:
    """Return a live (cached) connection for a named target."""
    if name not in _CONFIG:
        raise ValueError(f"Unknown database '{name}'. Known targets: {list(_CONFIG)}")
    conn = _POOL.get(name)
    if conn is None:
        conn = pyodbc.connect(_build_conn_str(_CONFIG[name]), autocommit=True)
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
