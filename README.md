# mcp-sql-multi

One MCP server that fronts **several SQL Server / Azure SQL / Synapse databases**
at once. Call `list_databases` without arguments first. Pass a name from
`connections.json` to the other tools as `database`.

[中文接入和操作指南](GUIDE.zh-CN.md)

This [personal fork](https://github.com/Wallisking1991/mcp-sql-multi) uses local
checks and builds. See [Development and delivery](#development-and-delivery).
The original project is [rajivdatta/mcp-sql-multi](https://github.com/rajivdatta/mcp-sql-multi).

## Tools

| Tool | Purpose |
| --- | --- |
| `list_databases` | List configured targets (name, server, database, auth, read-only). |
| `list_tables` | List base tables in a target (optional schema filter). |
| `describe_table` | Columns, types, lengths, nullability for a table. |
| `run_query` | Execute one SQL batch. Writable aliases use one managed transaction. |
| `inspect_database` | Choose `health`, `indexes`, `missing_indexes`, `requests` or `expensive_queries`. |
| `compare_schema` | Compare visible table/view columns across `database` and `other`, optionally filtered by schema. |
| `update_rows` | Preview a configured update by exact keys, then request confirmation and verify the result. |
| `create_database` | Create an empty SQL Server database after confirmation and check that it is ONLINE. |
| `start_maintenance` | Submit a confirmed `backup`, `verify` or `restore_copy` job on an enabled SQL Server target. |
| `maintenance_status` | Poll a job by alias and `job_id` in the same server process. |

### Execution and compatibility

Each call opens a separate connection, checks the catalog against the configured database
name (match casing exactly), disposes of the cursor and closes the connection. Session
settings, temporary tables and transactions do not carry over. A connection drop on a
read-only query can trigger one retry. A writable batch is never automatically replayed.

Use one call per unit of work. On writable targets, `run_query` turns autocommit off,
sets `XACT_ABORT ON`, processes all ODBC results, and only then commits. Errors before
commit trigger rollback. Use the alias to select the catalog. Omit `USE`, `GO`, explicit
transactions and `SET IMPLICIT_TRANSACTIONS`. Transaction control inside dynamic SQL
or stored procedures and nontransactional external effects cannot be managed reliably.
Commands that require autocommit need a dedicated tool. For a lost commit acknowledgement,
unconfirmed rollback, cancellation or transport timeout, reconcile against SQL Server
before retrying. An observed cancellation before commit requests rollback. It cannot undo
a commit already in progress.

Failures and refusals set the MCP tool error flag. Clients upgrading from the original
four-tool version must handle `isError`. One result set retains the JSON array, with a
warning prefix on overflow. A single update retains its affected-row message. Mixed
results are JSON text with an ordered `results` array. Entries contain either
`rows_affected` or `rows` and `truncated`. All result sets share the 1000-row budget.
Use explicit unique column aliases. Missing names become `column_1`, etc., and duplicates
receive collision-free numeric suffixes. The return budget does not limit rows modified.

DMVs require suitable SQL permissions and reflect cache history. Index hints are advisory.
Schema comparison covers visible columns, type attributes, defaults and nullability.
It rejects more than 50,000 columns per side and reports the first 1000 differences with
`total` and `truncated`. Filter by schema for a smaller comparison.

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

Copy the example, remove unused targets, and edit the remainder.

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
| `sql_mode` | writable only | `direct` (default), `confirm` (every raw SQL batch), or `tools_only` (disable raw SQL). |
| `updates` | writable only | Named update rules. See the `actions` example and the workflow below. |
| `create_database` | writable only | Enable with `{}` for server defaults or set `data_dir`. Disabled when absent. |
| `maintenance` | writable only | Server-side backup and optional restore directories. Disabled when absent. |
| `tenant_id` | `aad-broker` only | Optional Entra tenant. Other authentication modes reject this field at startup. |

Startup validates fields, booleans, ports, required auth settings, duplicate keys and
operation policies. An environment variable is checked when that target connects.
Restart the MCP server after changing the registry or credentials.

### Controlled changes and audit

Choose `tools_only` to limit an alias to dedicated operations. `direct` and `confirm`
also expose raw SQL, so the bounds in `updates` apply only to `update_rows`. Ensure an
agent that should only perform named changes has no other unrestricted login for that
database. The existing `readonly` guard and underlying SQL permissions still apply.

1. Configure an action with `schema`, `table`, a single unique integer or string `key`,
   allowed `columns` and `max_rows` (1–100). Use a unique indexed key and simple scalar values.
2. Call `update_rows` with the alias, action, key list and a map of new values. A preview
   returns `before`, `values` and `preview_id`. No write or lock is held over the prompt.
3. Repeat with the same arguments and `preview_id`. The host must confirm this exact change.
   The tool rechecks the configured columns under update and range locks, binds values as
   parameters, checks the affected count and reads back the new values before commit.
   Missing or changed rows, conversion mismatches and unexpected counts abort the operation.

Use a visible base table and the exact column names. The tool checks table metadata
at preview and again under lock. It refuses enabled UPDATE triggers and foreign key
actions that could modify additional rows. Changing a column of a unique key requires
database `VIEW DEFINITION` to check referencing tables. This check also covers computed
unique keys. The tool compares the keys returned by [OUTPUT](https://learn.microsoft.com/en-us/sql/t-sql/queries/output-clause-transact-sql?view=sql-server-ver17)
with the approved set and verifies every configured column before commit.

For exact numeric columns, use a JSON number or a decimal string. Prefer a string such
as `"12345678901234567890.12"` when the client may lose precision. Use ISO dates
(`"2026-12-18"`), local times or timestamps without offsets. Fractional seconds must
fit the target scale and Python's six-digit precision. Invalid dates and inexact decimal
values are refused. A mismatch on read-back rolls back the update.

#### Approval and audit

Use a trusted host that presents the entire proposal to the operator. In the MCP
confirmation form, check `value` and supply `approver` with an operator ID to approve.
Use 1–128 letters, digits, underscores, dots, @, plus signs, backslashes or hyphens.
A missing ID, declined form or unsupported confirmation prevents execution. Clients
that previously returned only a boolean need to support both fields. The operator ID
is a client declaration. Authenticating the operator is the host's responsibility.
The tool has no approval argument. Modern clients use a single-use challenge valid for
five minutes. The client sees the submitted SQL or proposed data. Avoid sensitive literals.

The process needs write access to `local/sql-audit/` next to the scripts. Protect and
rotate these daily UTC JSONL files. If the start record cannot be written, the tool
stops before execution. A failed completion log is reported on stderr.

- Each request has an `id`, tool, alias, argument digest and status. The server links
  confirmation rounds with `approval_id` and records the client-declared `approver`
  separately from SQL database users (`principals`) and original logins (`logins`) by
  alias. This includes both sides of schema comparisons and the maintenance connection.
- Match `kind=request` to `transaction`, `autocommit` or `maintenance` by `id`.
  The worker records its outcome even after the request is cancelled. A cancelled
  request can still have a committed transaction. Reconcile unknown or missing
  outcomes on the server before retrying.
- Logs include available row counts and maintenance `job_id`. SQL, data values, result
  rows, backup IDs, destination names, file paths and error text are omitted.

### Creating a database

Add `"create_database": {}` to a writable alias for SQL Server defaults. Alternatively,
use `"create_database": {"data_dir": "D:\\SQLData"}` to place both files under an
existing directory accessible to SQL Server. The service generates unique filenames
in that directory. Keep this setting absent on aliases that should not create databases.

Call `create_database` with `{"database":"admin","name":"Reporting_Stage"}`, replacing
`admin` with the enabled alias. The login needs permission to create a database.
Names must start with an ASCII letter and contain 1–64 ASCII letters, digits or
underscores. The tool requests confirmation even in `direct` mode, refuses existing
names, runs [CREATE DATABASE](https://learn.microsoft.com/en-us/sql/t-sql/statements/create-database-transact-sql?view=sql-server-ver17)
on a separate autocommit connection and checks for `ONLINE`. It never retries a creation.
If confirmation of the outcome is lost, inspect the server. To open the new database
through MCP, configure its alias and restart the process.

### Optional SQL Server maintenance

Add this field to a writable alias only after provisioning directories on the SQL Server
machine. Omit `restore_dir` to disable copy restores.

```json
{
  "maintenance": {
    "backup_dir": "D:\\SQLBackups",
    "restore_dir": "D:\\SQLRestore",
    "timeout_seconds": 3600
  }
}
```

All jobs require confirmation. Keep the SQL Server service account's directories private
and restrict backup creation and modification to trusted operators. The SQL login needs
the corresponding SQL permissions, including verification. Call `start_maintenance` with
`operation="backup"`. It writes a new `mcp_<backup_id>.bak` using COPY_ONLY and CHECKSUM
and runs RESTORE VERIFYONLY. Use the returned ID for `verify` or for `restore_copy` with
a new `restore_as` database name. Restore supports ordinary data/log files, uses MOVE to
generate new paths, and checks that the copy is ONLINE. It never requests REPLACE.
Verification does not substitute for a signed-off recovery drill or a data consistency check.

Poll `maintenance_status` with `database` and `job_id` until `succeeded`, `failed` or `unknown`.
Only two jobs can run per process, one per alias. The timeout is in seconds per statement
(1–86400, default 3600). History is limited to 100 jobs and is lost on process exit.
On failure or disconnect, inspect the reported phase and actual server state before retrying.
The tools never delete backups, partially created files or restored databases.

#### Auth modes (`auth`)

| Value | Use | Needs |
| --- | --- | --- |
| `sql` | SQL login | `user` + `password_env` |
| `aad-broker` | Entra via the Windows WAM broker; signs in once, then silently reuses the OS-cached token on every later start (recommended for prod/Synapse) | nothing — no secret stored; needs `azure-identity` + `azure-identity-broker` |
| `aad-integrated` | Azure AD via your signed-in Windows/Entra identity (silent SSO) | nothing — no secret stored |
| `aad-interactive` | Microsoft Entra interactive authentication, which can prompt on each connection | nothing |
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

`aad-broker` can reuse the Windows WAM token. Each call opens a new connection,
so `aad-interactive` can prompt for sign-in repeatedly.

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

- `server.py` registers the tools. `db.py` validates the registry and owns connections and transactions.
  `activity.py` handles confirmation and audit. `changes.py`, `reports.py` and `maintenance.py`
  implement the dedicated tools. Tests and packaging share the runtime file list in `scripts/check.py`.
- `tests/unit` uses simulated ODBC and identity providers. `tests/integration`
  launches a separate MCP process. A test adapter connects to a unique private
  LocalDB instance using Windows authentication. It creates fixture databases, checks
  rollback, concurrency, approvals, update limits, audit records, database creation, backup and recovery,
  drops the databases, stops and deletes the instance and checks the remaining logs.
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
