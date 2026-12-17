"""Run against temporary configuration only. Also runnable with the ZIP's runtime venv."""

import asyncio
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import pyodbc

HERE = Path(__file__).resolve()
DRIVER = "DRIVER={ODBC Driver 18 for SQL Server};"
INSTANCES = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/Microsoft SQL Server Local DB/Instances"


def cleanup_logs(instance):
    """LocalDB leaves diagnostic files behind even after a successful delete."""
    directory = INSTANCES / instance
    if not directory.exists():
        return
    if (
        not re.fullmatch("mcp_[0-9a-f]{32}", instance)
        or directory.resolve() != INSTANCES.resolve() / instance
    ):
        raise RuntimeError("Unexpected LocalDB log path")
    logs = list(directory.iterdir())
    for file in logs:
        if (
            not file.is_file()
            or file.is_symlink()
            or not re.fullmatch(
                r"Entropy\.bin|error\d*\.log|log(_\d+)?\.trc|(system_health|HkEngineEventFile)_\d+_\d+\.xel",
                file.name,
            )
        ):
            raise RuntimeError(f"Review unexpected LocalDB file: {file}")
    for file in logs:
        file.unlink()
    directory.rmdir()


def local_connection(instance, database):
    if not re.fullmatch("mcp_[0-9a-f]{32}", instance):
        raise ValueError("Not a test instance")
    return (
        DRIVER + f"SERVER=(localdb)\\{instance};DATABASE={database};"
        "Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;"
    )


@contextmanager
def private_database(tmp):
    """The SQL files live in this test's temp directory. Never share or reuse an instance."""
    instance = "mcp_" + uuid.uuid4().hex
    cli = "SqlLocalDB.exe"
    if (INSTANCES / instance).exists() or instance in subprocess.check_output(
        [cli, "info"], text=True
    ).splitlines():
        raise RuntimeError("Instance name collision")
    subprocess.run([cli, "create", instance, "17.0"], check=True)
    try:
        subprocess.run([cli, "start", instance], check=True)
        master = local_connection(instance, "master")
        pyodbc.pooling = False
        with closing(pyodbc.connect(master, autocommit=True, timeout=20)) as con:
            path = str(tmp).replace("'", "''")
            con.execute(
                f"CREATE DATABASE ReferenceDb ON (NAME=N'ReferenceDb', FILENAME=N'{path}\\ref.mdf') "
                f"LOG ON (NAME=N'ReferenceDb_log', FILENAME=N'{path}\\ref.ldf')"
            )
            con.execute(
                f"CREATE DATABASE Fixture ON (NAME=N'Fixture', FILENAME=N'{path}\\test.mdf') "
                f"LOG ON (NAME=N'Fixture_log', FILENAME=N'{path}\\test.ldf')"
            )
            try:
                con.execute("CREATE TABLE Fixture.dbo.Items (id int NOT NULL, label nvarchar(30))")
                con.execute("CREATE TABLE ReferenceDb.dbo.Items (id bigint NOT NULL, price money)")
                con.execute("CREATE INDEX IX_Item ON Fixture.dbo.Items (id)")
                con.execute("INSERT INTO Fixture.dbo.Items (id) VALUES (42)")
                yield instance
            finally:
                con.execute("IF DB_ID(N'FixtureNew') IS NOT NULL DROP DATABASE FixtureNew")
                con.execute("IF DB_ID(N'FixtureCopy') IS NOT NULL DROP DATABASE FixtureCopy")
                con.execute("DROP DATABASE Fixture")
                con.execute("DROP DATABASE ReferenceDb")
    finally:
        subprocess.run([cli, "stop", instance, "-k"], check=True)
        subprocess.run([cli, "delete", instance], check=True)
        cleanup_logs(instance)


def serve(app, instance):
    """Adapt only the ODBC endpoint for Windows integrated LocalDB. Ship no adapter."""
    connect = pyodbc.connect

    def trusted(connection_string, **kwargs):
        database = next(
            (db for db in ("ReferenceDb", "FixtureCopy") if f"DATABASE={db};" in connection_string),
            "Fixture",
        )
        if connection_string != (
            DRIVER + f"SERVER=example.invalid,1433;DATABASE={database};Encrypt=yes;"
            "TrustServerCertificate=no;Connection Timeout=30;"
            "Authentication=ActiveDirectoryIntegrated;"
        ):
            raise AssertionError("Unexpected ODBC settings")
        return connect(local_connection(instance, database), **kwargs)

    sys.path.insert(0, str(app))
    with patch.object(pyodbc, "connect", trusted):
        runpy.run_path(str(app / "server.py"), run_name="__main__")


async def exercise(app, cwd, instance=None):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    args = [str(app / "server.py")]
    if instance:
        args = ["-I", str(HERE), "serve", str(app), instance]
    transport = StdioTransport(command=sys.executable, args=args, cwd=str(cwd))
    prompts = []
    approve = False

    approver = "reviewer-17"

    async def authorize(message, *_):
        prompts.append(message)
        return {"value": approve, "approver": approver if approve else ""}

    async with Client(
        transport, timeout=30, elicitation_handler=authorize, mode="auto" if instance else "legacy"
    ) as client:
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {
            "list_databases",
            "list_tables",
            "describe_table",
            "run_query",
            "update_rows",
            "inspect_database",
            "compare_schema",
            "start_maintenance",
            "maintenance_status",
            "create_database",
        }

        async def call(tool, **kwargs):
            result = await client.call_tool(tool, kwargs)
            return result.content[0].text

        targets = json.loads(await call("list_databases"))
        flags = {target["name"]: target["readonly"] for target in targets}
        assert [t["name"] for t in targets if t.get("create_database")] == ["actions"]
        assert flags == {
            "test": True,
            "writer": False,
            "review": False,
            "actions": False,
            "ref": True,
            "copy": True,
        }
        refusal = await client.call_tool(
            "run_query", {"database": "test", "sql": "DELETE FROM dbo.Items"}, raise_on_error=False
        )
        assert refusal.is_error and "Refused:" in refusal.content[0].text
        for name in ("actions", "review"):
            denied = await client.call_tool(
                "run_query",
                {"database": name, "sql": "UPDATE dbo.Items SET id=18173 /*private-test-marker*/"},
                raise_on_error=False,
            )
            assert denied.is_error and "Refused:" in denied.content[0].text, denied
        assert len(prompts) == 1 and "18173" in prompts[0] and "Fixture" in prompts[0], prompts
        audit = next((app / "local" / "sql-audit").glob("*.jsonl")).read_text(encoding="utf8")
        assert "private-test-marker" not in audit and any(
            event["status"] == "error" and event.get("approval") == "declined"
            for event in map(json.loads, audit.splitlines())
        ), audit
        approve = True
        approver = ""
        no_id = await client.call_tool(
            "run_query", {"database": "review", "sql": "SELECT 1"}, raise_on_error=False
        )
        assert no_id.is_error and "approver" in no_id.content[0].text.lower(), no_id
        approver = "reviewer-17"
        if instance:
            tables = json.loads(await call("list_tables", database="test", schema="dbo"))
            assert {"TABLE_SCHEMA": "dbo", "TABLE_NAME": "Items"} in tables
            columns = json.loads(
                await call("describe_table", database="test", schema="dbo", table="Items")
            )
            assert columns[0]["COLUMN_NAME"] == "id" and columns[0]["DATA_TYPE"] == "int"
            rows = await call("run_query", database="test", sql="SELECT id FROM dbo.Items")
            assert json.loads(rows) == [{"id": 42}]
            batch = await client.call_tool(
                "run_query",
                {
                    "database": "writer",
                    "sql": "UPDATE dbo.Items SET id=43; INSERT INTO dbo.Items(id) VALUES(NULL);",
                },
                raise_on_error=False,
            )
            assert batch.is_error and "515" in batch.content[0].text, batch
            rows = await call("run_query", database="test", sql="SELECT id FROM dbo.Items")
            assert json.loads(rows) == [{"id": 42}], "Failed batch partially committed"

            async def write(sql):
                return await call("run_query", database="writer", sql=sql)

            session_query = "SELECT @@DATEFIRST AS d, @@TRANCOUNT AS n"
            baseline = json.loads(await write(session_query))
            await write("SET DATEFIRST 4" if baseline[0]["d"] != 4 else "SET DATEFIRST 6")
            assert json.loads(await write(session_query)) == baseline
            parallel = await asyncio.gather(
                *[
                    write(f"SET DATEFIRST {n}; WAITFOR DELAY '00:00:00.2'; SELECT @@DATEFIRST AS d")
                    for n in (1, 2, 3, 4)
                ]
            )
            assert [json.loads(result)[0]["d"] for result in parallel] == [1, 2, 3, 4]
            assert json.loads(await write(session_query)) == baseline
            for sql in ("USE tempdb", "BEGIN TRANSACTION", "COMMIT TRANSACTION"):
                blocked = await client.call_tool(
                    "run_query", {"database": "writer", "sql": sql}, raise_on_error=False
                )
                assert blocked.is_error, blocked
            assert json.loads(await write("SELECT DB_NAME() AS name")) == [{"name": "Fixture"}]
            result = json.loads(
                await write(
                    "UPDATE dbo.Items SET id=44; SELECT id, id+1 AS id FROM dbo.Items; SELECT 5 AS n"
                )
            )
            assert result["results"] == [
                {"rows_affected": 1},
                {"rows": [{"id": 44, "id_2": 45}], "truncated": False},
                {"rows": [{"n": 5}], "truncated": False},
            ], result
            assert json.loads(await write("SELECT id FROM dbo.Items")) == [{"id": 44}]
            approve = True
            await call("run_query", database="review", sql="UPDATE dbo.Items SET id=45")
            assert json.loads(await write("SELECT id FROM dbo.Items")) == [{"id": 45}]
            assert len(prompts) == 3
            args_update = dict(
                database="actions", action="label", keys=[45], values={"label": "approved"}
            )

            async def should_fail(operation, params, reason):
                failure = await client.call_tool(operation, params, raise_on_error=False)
                assert failure.is_error and reason in failure.content[0].text, failure

            create = {"database": "actions", "name": "FixtureNew"}
            for field in (
                {"database": "test"},
                {"database": "writer"},
                {"name": "master"},
                {"name": "not]valid"},
            ):
                await should_fail("create_database", {**create, **field}, "Refused")
            await should_fail(
                "run_query",
                {"database": "writer", "sql": "CREATE DATABASE FixtureNew"},
                "create_database",
            )
            approve = False
            await should_fail("create_database", create, "Refused")
            assert json.loads(await write("SELECT DB_ID(N'FixtureNew') AS id")) == [{"id": None}]
            approve = True
            created = json.loads(await call("create_database", **create))
            assert created == {"name": "FixtureNew", "state": "ONLINE"}
            assert "FixtureNew" in prompts[-1]
            assert json.loads(
                await write(
                    "SELECT state_desc AS state FROM sys.databases WHERE name=N'FixtureNew'"
                )
            ) == [{"state": "ONLINE"}]
            await should_fail("create_database", create, "already exists")

            invalid: list[dict] = [{"keys": [45, 46]}, {"values": {"id": 1}}, {"database": "test"}]
            for extra in invalid:
                await should_fail("update_rows", {**args_update, **extra}, "Refused")
            preview = json.loads(await call("update_rows", **args_update))
            assert preview["before"] == [{"id": 45, "label": None}]
            await write("UPDATE dbo.Items SET label='other'")
            await should_fail(
                "update_rows", dict(args_update, preview_id=preview["preview_id"]), "changed"
            )
            new = json.loads(await call("update_rows", **args_update))
            approve = False
            request = dict(args_update, preview_id=new["preview_id"])
            await should_fail("update_rows", request, "Refused")
            assert json.loads(await write("SELECT label FROM dbo.Items")) == [{"label": "other"}]
            approve = True
            await write("INSERT INTO dbo.Items(id,label) VALUES(46,'untouched')")
            await write(
                "CREATE TRIGGER dbo.SyncLabel ON dbo.Items AFTER UPDATE AS "
                "BEGIN SET NOCOUNT ON; UPDATE dbo.Items SET label='changed' WHERE id=46; END"
            )
            await should_fail("update_rows", request, "trigger")
            assert json.loads(await write("SELECT id,label FROM dbo.Items ORDER BY id")) == [
                {"id": 45, "label": "other"},
                {"id": 46, "label": "untouched"},
            ]
            await write("DROP TRIGGER dbo.SyncLabel")
            await write("DELETE FROM dbo.Items WHERE id=46")
            await write(
                "CREATE TRIGGER dbo.RewriteLabel ON dbo.Items AFTER UPDATE AS "
                "BEGIN SET NOCOUNT ON; UPDATE dbo.Items SET label='triggered'; END"
            )
            await should_fail("update_rows", request, "trigger")
            assert json.loads(await write("SELECT label FROM dbo.Items")) == [{"label": "other"}]
            await write("DROP TRIGGER dbo.RewriteLabel")
            await write("CREATE UNIQUE INDEX UX_Label ON dbo.Items(label)")
            await write(
                "CREATE TABLE dbo.Related(label nvarchar(30) REFERENCES dbo.Items(label) ON UPDATE CASCADE);"
                "INSERT INTO dbo.Related VALUES('other')"
            )
            await should_fail("update_rows", request, "cascade")
            assert json.loads(await write("SELECT label FROM dbo.Related")) == [{"label": "other"}]
            await write("DROP TABLE dbo.Related")
            await write("DROP INDEX UX_Label ON dbo.Items")
            result = json.loads(await call("update_rows", **request))
            assert (
                result["after"] == [{"id": 45, "label": "approved"}]
                and result["rows_affected"] == 1
            )
            assert json.loads(await write("SELECT label FROM dbo.Items")) == [{"label": "approved"}]
            await should_fail("update_rows", request, "changed")
            health = json.loads(await call("inspect_database", database="test", report="health"))
            assert health[0]["database_name"] == "Fixture" and health[0]["state"] == "ONLINE"
            indexes = json.loads(await call("inspect_database", database="test", report="indexes"))
            assert any(r["index_name"] == "IX_Item" for r in indexes)
            for report in ("requests", "expensive_queries", "missing_indexes"):
                assert isinstance(
                    json.loads(await call("inspect_database", database="test", report=report)), list
                )
            diff = json.loads(
                await call("compare_schema", database="test", other="ref", schema="dbo")
            )
            assert {row["column"]: row["difference"] for row in diff["changes"]} == {
                "id": "changed",
                "label": "only_in_database",
                "price": "only_in_other",
            }, diff
            await write(
                "CREATE TABLE dbo.Billing(id int PRIMARY KEY, amount decimal(24,2), "
                "due date, changed datetime2(3), due_time time(4), refined datetime2(6)); INSERT INTO dbo.Billing(id) VALUES(7)"
            )
            billing = {"database": "actions", "action": "bill", "keys": [7]}
            for values in (
                {
                    "amount": 12.34,
                    "due": "2026-12-18",
                    "changed": "2026-12-17T01:02:03.456",
                    "due_time": "13:16:55.3456",
                    "refined": "2026-12-17T11:22:33.123456",
                },
                {"amount": "12345678901234567890.12", "due": None},
            ):
                plan = json.loads(await call("update_rows", **billing, values=values))
                updated = json.loads(
                    await call(
                        "update_rows", **billing, values=values, preview_id=plan["preview_id"]
                    )
                )
                actual = updated["after"][0]
                assert actual["amount"] == str(values["amount"]) and actual["due"] == values["due"]
                assert actual["changed"] == "2026-12-17 01:02:03.456000"
                assert actual["due_time"] == "13:16:55.345600"
                assert actual["refined"] == "2026-12-17 11:22:33.123456"
            for bad in (
                {"amount": "12.345"},
                {"due": "2026-02-30"},
                {"due_time": "03:55:02.34567"},
                {"changed": "2026-12-17T01:02:03.1234"},
            ):
                await should_fail("update_rows", dict(billing, values=bad), "Refused")
            clipped = await call(
                "run_query",
                database="test",
                sql=(
                    "SELECT TOP (1001) 1 AS n FROM sys.all_objects a CROSS JOIN sys.all_objects b"
                ),
            )
            warning, payload = clipped.split("\n", 1)
            assert (
                warning.startswith("WARNING: truncated at 1000")
                and len(json.loads(payload)) == 1000
            )
            await should_fail(
                "start_maintenance", {"database": "test", "operation": "backup"}, "Refused"
            )
            await should_fail(
                "start_maintenance",
                {"database": "writer", "operation": "verify", "backup_id": "../path"},
                "Refused",
            )
            approve = False
            await should_fail(
                "start_maintenance", {"database": "writer", "operation": "backup"}, "Refused"
            )
            approve = True

            async def job(operation, **kwargs):
                task = json.loads(
                    await call(
                        "start_maintenance", database="writer", operation=operation, **kwargs
                    )
                )
                async with asyncio.timeout(45):
                    while True:
                        info = json.loads(
                            await call(
                                "maintenance_status", database="writer", job_id=task["job_id"]
                            )
                        )
                        if info["status"] in ("succeeded", "failed", "unknown"):
                            return info
                        await asyncio.sleep(0.1)

            backup = await job("backup")
            assert backup["status"] == "succeeded" and backup["verified"], backup
            backup_id = backup["backup_id"]
            verified = await job("verify", backup_id=backup_id)
            assert verified["status"] == "succeeded", verified
            collision = await job("restore_copy", backup_id=backup_id, restore_as="ReferenceDb")
            assert collision["status"] == "failed" and "exists" in collision["error"], collision
            await write("UPDATE dbo.Items SET label='after backup'")
            restored = await job("restore_copy", backup_id=backup_id, restore_as="FixtureCopy")
            assert restored["status"] == "succeeded", restored
            copied = json.loads(
                await call("run_query", database="copy", sql="SELECT label FROM dbo.Items")
            )
            assert copied == [{"label": "approved"}]
            assert json.loads(await write("SELECT label FROM dbo.Items")) == [
                {"label": "after backup"}
            ]
            text = "".join(
                log.read_text(encoding="utf8") for log in (app / "local/sql-audit").glob("*.jsonl")
            )
            for private in (
                "backup_id",
                "restore_as",
                "FixtureCopy",
                "FixtureNew",
                backup_id,
                "private-test-marker",
                str(cwd),
            ):
                assert private not in text, private
            events = [json.loads(line) for line in text.splitlines()]
            for task in (backup, verified, collision, restored):
                job_events = [e for e in events if e.get("job_id") == task["job_id"]]
                finished = next(e for e in job_events if e.get("kind") == "maintenance")
                assert finished["principals"]["writer"] and finished["logins"]["writer"]
                assert finished["status"] == task["status"]
                assert finished["approver"] == approver
                assert finished["approver_source"] == "client_form"
                assert any(finished["approval_id"] in prompt for prompt in prompts)
                assert any(
                    e["kind"] == "request"
                    and e["id"] == finished["id"]
                    and e["sha256"] == finished["sha256"]
                    for e in job_events
                )
            assert any(
                e["kind"] == "autocommit"
                and e["tool"] == "create_database"
                and e["status"] == "succeeded"
                for e in events
            )
            for tool in ("run_query", "update_rows", "start_maintenance", "create_database"):
                approved = [
                    e
                    for e in events
                    if e["tool"] == tool and e.get("approval") == "approved" and e["status"] == "ok"
                ]
                assert approved and all(
                    e.get("approver") == approver and e.get("approval_id") for e in approved
                )
    print("MCP stdio passed:", "LocalDB queries" if instance else "discovery and write refusal")


def smoke(mode, extracted=None):
    if not __debug__:
        raise RuntimeError("Run without -O so assertions are active")
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        if extracted is None:
            app = tmp / "source"
            app.mkdir()
            root = HERE.parents[2]
            for name in runpy.run_path(str(root / "scripts" / "check.py"))["SOURCES"]:
                shutil.copyfile(root / name, app / name)
        else:
            app = Path(extracted).resolve()
        if (app / ".env").exists():
            raise RuntimeError("Refusing to load private configuration")
        config = app / "connections.json"
        writer = {
            "server": "example.invalid",
            "database": "Fixture",
            "auth": "aad-integrated",
            "readonly": False,
        }
        with config.open("x", encoding="utf-8") as f:
            json.dump(
                {
                    "test": {
                        "server": "example.invalid",
                        "database": "Fixture",
                        "auth": "aad-integrated",
                    },
                    "writer": dict(
                        writer, maintenance={"backup_dir": str(tmp), "restore_dir": str(tmp)}
                    ),
                    "copy": dict(writer, database="FixtureCopy", readonly=True),
                    "ref": dict(writer, database="ReferenceDb", readonly=True),
                    "review": dict(writer, sql_mode="confirm"),
                    "actions": dict(
                        writer,
                        sql_mode="tools_only",
                        create_database={"data_dir": str(tmp)},
                        updates={
                            "bill": {
                                "schema": "dbo",
                                "table": "Billing",
                                "key": "id",
                                "columns": ["amount", "due", "changed", "due_time", "refined"],
                                "max_rows": 1,
                            },
                            "label": {
                                "schema": "dbo",
                                "table": "Items",
                                "key": "id",
                                "columns": ["label"],
                                "max_rows": 1,
                            },
                        },
                    ),
                },
                f,
            )
        try:
            if mode in ("discovery", "all"):
                asyncio.run(exercise(app, tmp))
            if mode in ("localdb", "all"):
                with private_database(tmp) as instance:
                    asyncio.run(exercise(app, app, instance))
        finally:
            config.unlink()


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve(Path(sys.argv[2]), sys.argv[3])
    elif sys.argv[1] in ("discovery", "localdb", "all"):
        smoke(*sys.argv[1:])
    else:
        raise SystemExit("Choose discovery, localdb or all")
