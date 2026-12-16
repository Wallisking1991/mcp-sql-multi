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
                f"CREATE DATABASE Fixture ON (NAME=N'Fixture', FILENAME=N'{path}\\test.mdf') "
                f"LOG ON (NAME=N'Fixture_log', FILENAME=N'{path}\\test.ldf')"
            )
            try:
                con.execute("CREATE TABLE Fixture.dbo.Items (id int NOT NULL)")
                con.execute("INSERT INTO Fixture.dbo.Items (id) VALUES (42)")
                yield instance
            finally:
                con.execute("DROP DATABASE Fixture")
    finally:
        subprocess.run([cli, "stop", instance, "-k"], check=True)
        subprocess.run([cli, "delete", instance], check=True)
        cleanup_logs(instance)


def serve(app, instance):
    """Adapt only the ODBC endpoint for Windows integrated LocalDB. Ship no adapter."""
    connect = pyodbc.connect

    def trusted(connection_string, **kwargs):
        if connection_string != (
            DRIVER + "SERVER=example.invalid,1433;DATABASE=Fixture;Encrypt=yes;"
            "TrustServerCertificate=no;Connection Timeout=30;"
            "Authentication=ActiveDirectoryIntegrated;"
        ):
            raise AssertionError("Unexpected ODBC settings")
        return connect(local_connection(instance, "Fixture"), **kwargs)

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
    async with Client(transport, timeout=30) as client:
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {
            "list_databases",
            "list_tables",
            "describe_table",
            "run_query",
        }

        async def call(tool, **kwargs):
            result = await client.call_tool(tool, kwargs)
            return result.content[0].text

        targets = json.loads(await call("list_databases"))
        assert len(targets) == 1 and targets[0]["readonly"] and targets[0]["name"] == "test"
        refusal = await call("run_query", database="test", sql="DELETE FROM dbo.Items")
        assert refusal.startswith("Refused:")
        if instance:
            tables = json.loads(await call("list_tables", database="test", schema="dbo"))
            assert {"TABLE_SCHEMA": "dbo", "TABLE_NAME": "Items"} in tables
            columns = json.loads(
                await call("describe_table", database="test", schema="dbo", table="Items")
            )
            assert columns[0]["COLUMN_NAME"] == "id" and columns[0]["DATA_TYPE"] == "int"
            rows = await call("run_query", database="test", sql="SELECT id FROM dbo.Items")
            assert json.loads(rows) == [{"id": 42}]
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
    print("MCP stdio passed:", "LocalDB queries" if instance else "discovery and write refusal")


def smoke(mode, extracted=None):
    if not __debug__:
        raise RuntimeError("Run without -O so assertions are active")
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        if extracted is None:
            app = tmp / "source"
            app.mkdir()
            for name in ["server.py", "db.py"]:
                shutil.copyfile(HERE.parents[2] / name, app / name)
        else:
            app = Path(extracted).resolve()
        if (app / ".env").exists():
            raise RuntimeError("Refusing to load private configuration")
        config = app / "connections.json"
        with config.open("x", encoding="utf-8") as f:
            json.dump(
                {
                    "test": {
                        "server": "example.invalid",
                        "database": "Fixture",
                        "auth": "aad-integrated",
                    }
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
