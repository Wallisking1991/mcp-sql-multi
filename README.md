# mcp-sql-multi

One MCP server that fronts **several SQL Server / Azure SQL / Synapse databases**
at once. Call `list_databases` without arguments first. Pass a name from
`connections.json` to the other tools as `database`.

This [personal fork](https://github.com/Wallisking1991/mcp-sql-multi) uses local
checks and builds. See [Development and delivery](#development-and-delivery).
The original project is [rajivdatta/mcp-sql-multi](https://github.com/rajivdatta/mcp-sql-multi).

## Tools

| Tool | Purpose |
| --- | --- |
| `list_databases` | List configured targets (name, server, database, auth, read-only). |
| `list_tables` | List base tables in a target (optional schema filter). |
| `describe_table` | Columns, types, lengths, nullability for a table. |
| `run_query` | Return up to 1000 rows as JSON text. Truncation prepends a warning. Errors, refusals and affected row counts are text. |

## Prerequisites

- **Windows x64 and CPython 3.15** for the supplied wheel hashes and local workflow.
  The original source targeted Python 3.10+. New dependency versions can require
  3.11 or later. Other Python versions and operating systems need their own
  dependency resolution and testing. Windows WAM and interactive ODBC login
  require Windows in this setup.
- **Microsoft ODBC Driver 18 for SQL Server** — install from
  https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server
  (the connection strings use `DRIVER={ODBC Driver 18 for SQL Server}`).
- Network access / firewall allowance to each database server.

---

## Setup (step by step)

### 1. Install

```powershell
git clone https://github.com/Wallisking1991/mcp-sql-multi.git
cd mcp-sql-multi
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: --require-hashes -r requirements.lock
.\.venv\Scripts\python.exe -m pip check
```

For a release ZIP, verify its SHA-256, extract into a new directory and run the
commands starting at `py` from that directory. The ZIP includes the runtime
lock and examples. Obtain Python, ODBC and the locked wheels separately.
Keep the previous directory until the replacement passes its smoke check.

### 2. Define your databases (`connections.json`)

Copy the example and edit it:

```powershell
copy connections.example.json connections.json
```

`connections.json` is git-ignored (it holds your server names and logins).
Each top-level key is a target name you'll pass to the tools. Example:

```jsonc
{
  "dev": {
    "server": "your-dev.database.windows.net",  // host
    "port": 1433,
    "database": "YourDevDb",
    "auth": "sql",                               // see auth modes below
    "user": "your_login",
    "password_env": "DEV_PASSWORD",              // env var holding the password
    "trust_cert": true,
    "readonly": false
  },
  "prod": {
    "server": "your-prod.database.windows.net",
    "port": 1433,
    "database": "YourProdDb",
    "auth": "aad-broker",                        // Windows WAM broker, silent after first sign-in, no secret
    "trust_cert": false,
    "readonly": true
  }
}
```

#### Per-target field reference

| Field | Required | Notes |
| --- | --- | --- |
| `server` | yes | Hostname (e.g. `mysrv.database.windows.net`). |
| `port` | optional | Defaults to `1433`. |
| `database` | yes | Database/pool name. |
| `auth` | optional | Defaults to `sql`. See modes below. |
| `user` | for `sql` | SQL login name. |
| `password_env` | for `sql` | **Name of an env var** holding the password (never the password itself). |
| `client_id` / `client_secret_env` | for `aad-service-principal` | App id + env var holding its secret. |
| `trust_cert` | optional | `true` adds `TrustServerCertificate=yes` (use for self-signed/dev). Azure SQL: `false`. |
| `readonly` | optional | `true` blocks write/DDL statements on that target. Defaults to read-only-safe. |

#### Auth modes (`auth`)

| Value | Use | Needs |
| --- | --- | --- |
| `sql` | SQL login | `user` + `password_env` |
| `aad-broker` | Entra via the Windows WAM broker; signs in once, then silently reuses the OS-cached token on every later start (recommended for prod/Synapse) | nothing — no secret stored; needs `azure-identity` + `azure-identity-broker` |
| `aad-integrated` | Azure AD via your signed-in Windows/Entra identity (silent SSO) | nothing — no secret stored |
| `aad-interactive` | Azure AD with a browser sign-in popup (**every new process**) | nothing |
| `aad-service-principal` | Azure AD app/service principal | `client_id` + `client_secret_env` |

Tip: mark prod or shared targets `"readonly": true`.

### 3. Supply passwords (`.env`)

Supply the variables named by `password_env` (SQL) and `client_secret_env`
(service principal) in the server process environment or in a private `.env`
copied from `.env.example`. Existing environment variables take precedence.
Both files, `.env` and the required UTF-8 `connections.json`, are resolved
beside `db.py`, independent of the caller's working directory.

```
DEV_PASSWORD=your-dev-sql-password
```

`.env` is git-ignored. `aad-broker` / `aad-integrated` / `aad-interactive`
targets need no secret here.

### 4. Verify configuration and start

```powershell
.\.venv\Scripts\python.exe -c "import db; print(len(db.list_targets()))"
.\.venv\Scripts\python.exe server.py
```

The first command reads configuration without connecting. The second starts
the stdio server and waits for an MCP client. Stop it with Ctrl+C after a
manual startup check. Calling `list_tables`, `describe_table` or an accepted
`run_query` actually connects to the selected target. Use the isolated tests
below for development.

`aad-broker` targets sign in once via the Windows WAM broker, then connect
silently on later runs; `aad-interactive` targets pop a browser sign-in on the
first query of every new process.

### 5. Register with your MCP host

See [`examples/mcp.json`](examples/mcp.json) — point `command` at the venv's
Python and `args` at `server.py`. Keep passwords in this folder's `.env`, **not**
in the host's `env` block: host config files are routinely pasted into issues and
chat threads when troubleshooting, and a secret in one leaks with it.

```json
{
  "mcpServers": {
    "sql-multi": {
      "command": "C:\\path\\to\\mcp-sql-multi\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\mcp-sql-multi\\server.py"],
      "env": {}
    }
  }
}
```

Restart your MCP client, then try: *"using sql-multi, list databases"* →
*"list tables in dev"*.

### Use with Claude Desktop

[Claude Desktop](https://claude.ai/download) reads its MCP servers from
`claude_desktop_config.json`. Open it from **Settings → Developer → Edit Config**
(this creates the file if it doesn't exist), or edit it directly:

- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Add this server under `mcpServers`, using **absolute paths** to the venv's
Python and `server.py` (passwords stay in `.env`, never in `env`):

```json
{
  "mcpServers": {
    "sql-multi": {
      "command": "C:\\path\\to\\mcp-sql-multi\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\mcp-sql-multi\\server.py"],
      "env": {}
    }
  }
}
```

On macOS the paths are POSIX, e.g. `"command": "/Users/you/mcp-sql-multi/.venv/bin/python"`.
Save the file and **fully quit and reopen Claude Desktop** (use *Quit* from the
tray/menu-bar icon — closing the window isn't enough). The server's tools then
appear in the tools (🔌) menu of a new chat.

## Safety

**The `readonly` flag is a typo-catcher, not the security boundary.** The real
boundary is the permission set of the login behind each target. A keyword
blocklist alone is bypassable — `SELECT ... INTO t` creates a table without using
a blocked keyword, and T-SQL lets a stored procedure be invoked as the first
statement of a batch with no `EXEC` at all. So:

- **Back every read-only target with a read-only principal** (`db_datareader`, or
  an explicit `CONNECT` + `SELECT` grant and nothing more). If the login can
  write, the target can be written to eventually, whatever this server does.
- In-server enforcement on read-only targets is two layers, applied after
  comments are stripped and string literals are blanked (so a keyword appearing
  in *data* no longer causes a false refusal):
  1. a blocklist of mutating/escalating/locking constructs — including `INTO`,
     `sp_*`/`xp_*`, `OPENROWSET`, `WAITFOR` and the lock hints; and
  2. an allowlist requiring **every** statement to open with `SELECT`, `WITH`,
     `DECLARE`, `SET` or `PRINT`, so unanticipated syntax is refused by default
     rather than permitted by omission.
- Results capped at 1000 rows, and a truncated result is **labelled** as such —
  do not total or summarise a result carrying that warning.
- 60-second query timeout.
- Connections use `Encrypt=yes`. Leave `trust_cert` at `false` for Azure SQL
  (it presents a valid certificate); `true` skips certificate validation and
  should be reserved for genuinely self-signed dev servers.
- `connections.json` and `.env` are git-ignored, so server names, logins, and
  passwords are never committed.

## Development and delivery

Run the following from the repository root in PowerShell 7. Use a clean Windows
x64 CPython 3.15 environment. The local reference toolchain is Python 3.15.3,
pip 26.3.1, Git for Windows 2.56.1, ODBC Driver 18.7 and SQL Server 2025 LocalDB
(`SqlLocalDB.exe` on PATH). No application credentials are needed to run tests.

- `server.py` registers the tools. `db.py` loads the connection registry and manages connections.
- `tests/unit` uses simulated ODBC and identity providers. `tests/integration`
  launches a separate MCP process. A test adapter connects to a unique private
  LocalDB instance using Windows authentication. It creates and drops a fixture
  database, stops and deletes the instance and checks the remaining logs.
  Live Entra, Azure SQL and Synapse sign-ins need a separate environment.
- `scripts/` and `.githooks/` are development tools. `local/` holds disposable
  wheels, caches and validation evidence. `dist/` holds versioned build results.
  Keep these folders and real configuration out of commits and release ZIPs.

### Bootstrap and change checks

Use a fresh clone for these commands. If you already created a runtime-only
venv in this clone, keep it separate from the development venv.

```powershell
py -3.15 -m venv --without-pip .venv
py -3.15 -m pip download --only-binary=:all: --require-hashes -r requirements-dev.lock -d local/wheels
py -3.15 -m pip --python .venv install --no-index --find-links local/wheels --require-hashes -r requirements-dev.lock
$python = '.\.venv\Scripts\python.exe'
git config --local core.hooksPath .githooks
& $python scripts/check.py changed
& $python -m pytest -q tests/unit
& $python -m pytest -q tests/integration
```

`changed` includes staged, unstaged and untracked files. Documentation and
example changes check whitespace and example structure. Changes confined to
one test directory check that suite. Application changes check both suites.
Shared configuration, locks and unclassified changes trigger the full set of
checks. An empty diff performs the example checks only.

The pre-commit hook checks the staged Git tree, including partially staged
files. Use `& $python scripts/check.py staged` to reproduce it. To undo hook
registration in a clone with no previous override, run
`git config --local --unset core.hooksPath`.

### Update dependencies

Edit direct requirements in `requirements.txt` or `requirements-dev.in`.
Resolve and review changes in a disposable clone using the verified development
environment. Use a new, empty wheel directory for each update. The commands
below assume that `local/new-wheels` does not yet exist.

```powershell
& $python -m pip download --only-binary=:all: -r requirements-dev.in -d local/new-wheels
$flags = @('--upgrade','--no-index','--find-links','local/new-wheels','--no-emit-find-links','--no-header','--no-annotate','--no-emit-index-url','--allow-unsafe','--generate-hashes','--strip-extras','--no-reuse-hashes')
& $python -m piptools compile @flags -o requirements.lock requirements.txt
& $python -m piptools compile @flags -o requirements-dev.lock requirements-dev.in
git diff -- requirements.lock requirements-dev.lock
```

Recreate the development environment and refresh `local/wheels` from the
reviewed locks using the bootstrap steps. The locks include hashes for the
selected Windows wheels. Do not copy a virtual environment between machines.

### Commit, verify and push

```powershell
git fetch --no-tags origin main
git merge --no-edit origin/main
git status --short
git add -p
git diff --cached --check
git commit -m "test: cover the changed behavior"
& $python scripts/check.py full
git log --oneline origin/main..HEAD
```

Stage new files explicitly. Resolve any merge conflicts locally. Run `full`
on a clean final commit. It checks the committed snapshot with pip, byte
compilation, Ruff format and lint, mypy using the installed pyodbc stub,
pytest including LocalDB and a strict installed-package audit. The audit
looks up public package names and versions on PyPI. It does not inspect
Windows system components. An incomplete scan blocks successful verification.

Run the next commands only when publishing the commits is intended.

```powershell
git push origin HEAD:main
git rev-parse HEAD
git ls-remote origin refs/heads/main
```

Compare both hashes. Pre-push checks the outgoing commit IDs against the
live main branch. It can reuse a successful check for the same commit, tool
versions, driver and environment for up to 24 hours. If the remote advances,
fetch, integrate and recheck. Do not force push.

### Build and verify a ZIP

Check out the exact commit to build. A rehearsal needs a local commit.
A formal build also fetches the current origin main branch and verifies that
the commit is in its history. Select the appropriate command.

```powershell
$commit = git rev-parse HEAD
& $python scripts/package.py rehearse --commit $commit
# Only for an approved release already present on origin/main
& $python scripts/package.py formal --commit $commit
```

Each build exports the committed runtime files into
`dist/<commit>/<mode>/<UTC timestamp>/`. The builder checks the ZIP file list
and contents, installs hashed wheels in a fresh venv, audits the installed
packages, and runs the MCP and LocalDB smoke tests using the extracted files.
The ZIP appears only on success, alongside `manifest.json`, `SHA256SUMS`,
`runtime-audit.json` and `verification.json`. Neither command uploads or
registers the server. Verify a received ZIP using `Get-FileHash -Algorithm SHA256`
and compare with a trusted checksum. For rollback, restore the previous
client paths and private configuration and restart the client.

### Troubleshooting

- Check `local/checks/<commit>.json` for successful full checks and
  `local/audit.json` for the most recent completed development scan.
  Inspect the first failing command in the console. A failed scan or
  an unavailable advisory service leaves security status unverified.
- If a wheel is missing or its hash differs, check the Python architecture
  and repopulate `local/wheels` from the reviewed lock. If the directory
  is absent the tools can use PyPI. Keep hash checks enabled.
- Use `SqlLocalDB versions` and `& $python -m pytest -s tests/integration`
  to diagnose the test instance. Inspect any leftover instance by its exact
  printed name and confirm ownership before cleanup. Never target a shared
  database. A failed startup usually means missing `connections.json` or
  a missing dependency. Keep server logs and credentials out of issue reports.

## License

[MIT](LICENSE) (c) 2026 Rajiv Datta
