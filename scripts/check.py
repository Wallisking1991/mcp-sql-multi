"""Check working changes, a staged tree, or a clean committed snapshot."""

import argparse
import hashlib
import io
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "local"
PYTHON = sys.executable
SOURCES = ("db.py", "server.py", "activity.py", "changes.py", "reports.py", "maintenance.py")
EXAMPLES = ("connections.example.json", "examples/mcp.json", ".env.example")


def run(*args, cwd=ROOT):
    print("+", *args, flush=True)
    subprocess.run(args, cwd=cwd, check=True)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT).decode("utf-8").strip("\r\n")


@contextmanager
def snapshot(tree):
    """Read only the specified Git tree. Never copy the live configuration."""
    LOCAL.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=LOCAL) as tmp:
        archive = subprocess.check_output(["git", "archive", "--format=zip", tree], cwd=ROOT)
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            if any(Path(name).name in (".env", "connections.json") for name in z.namelist()):
                raise SystemExit("Private configuration must not be tracked")
            z.extractall(tmp)
        yield Path(tmp)


def changed_paths(staged):
    diff = ["diff", "--no-renames", *(["--cached"] if staged else ["HEAD"])]
    run("git", *diff, "--check")
    files = git(*diff, "--name-only", "-z")
    if not staged:
        files += git("ls-files", "--others", "--exclude-standard", "-z")
    return set(files.split("\0")) - {""}


def examples(src):
    targets = json.loads((src / EXAMPLES[0]).read_text(encoding="utf-8"))
    host = json.loads((src / EXAMPLES[1]).read_text(encoding="utf-8"))
    entry = host["mcpServers"]["sql-multi"]
    env = (src / EXAMPLES[2]).read_text(encoding="utf-8")
    if entry.get("env") or not entry["args"][0].endswith("server.py"):
        raise SystemExit("Invalid host example")
    for target in targets.values():
        if not target.get("server") or not target.get("database") or "password" in target:
            raise SystemExit("Invalid connection example")
        if "password_env" in target and target["password_env"] + "=" not in env:
            raise SystemExit("Missing password variable in .env.example")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def packages(site):
    return {
        re.sub(r"[-_.]+", "-", d.name).lower(): d.version
        for d in metadata.distributions(path=[str(site)])
    }


def locked(src, name):
    pins = {}
    for line in (src / name).read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([a-zA-Z0-9_.-]+)==([^\s\\]+)", line)
        if match:
            pins[re.sub(r"[-_.]+", "-", match[1]).lower()] = match[2]
    if not pins:
        raise SystemExit(f"No pins in {name}")
    return pins


def check_dependencies(src, site, *, development):
    expected = locked(src, "requirements.lock")
    dev = locked(src, "requirements-dev.lock")
    if not expected.items() <= dev.items():
        raise SystemExit("Runtime and development locks disagree")
    wanted = dev if development else {**expected, "pip": dev["pip"]}
    actual = packages(site)
    if actual != wanted:
        raise SystemExit(f"Recreate the venv. Lock differences: {actual.items() ^ wanted.items()}")
    return actual


def wheel_source():
    wheels = LOCAL / "wheels"
    return ["--no-index", "--find-links", wheels] if wheels.is_dir() else []


def audit(site, report):
    """Audit installed distributions and fail closed on partial results."""
    report.parent.mkdir(parents=True, exist_ok=True)
    run(
        PYTHON,
        "-I",
        "-m",
        "pip_audit",
        "--strict",
        "--path",
        site,
        "--cache-dir",
        LOCAL / "audit-cache",
        "--format=json",
        "--progress-spinner=off",
        "--output",
        report,
    )
    deps = json.loads(report.read_text(encoding="utf-8"))["dependencies"]
    scanned = {
        re.sub(r"[-_.]+", "-", dep["name"]).lower(): dep["version"]
        for dep in deps
        if dep.get("vulns") == []
    }
    if scanned != packages(site):
        raise SystemExit("Incomplete security audit. See " + str(report))
    return deps


def inspect_tree(src, paths=None):
    examples(src)
    if paths is not None and paths <= {"README.md", "LICENSE", *EXAMPLES}:
        print("Documentation and configuration examples checked.")
        return
    unit = paths and all(p.startswith("tests/unit/") for p in paths)
    integration = paths and all(p.startswith("tests/integration/") for p in paths)
    targets = ("tests/unit",) if unit else ("tests/integration",) if integration else ("tests",)
    full = not (unit or integration or (paths and paths <= set(SOURCES)))
    files = [*SOURCES, "scripts", *targets]
    site = Path(sys.prefix) / "Lib" / "site-packages"
    if full:
        check_dependencies(src, site, development=True)
        run(PYTHON, "-I", "-m", "pip", "check", cwd=src)
        for lock in ("requirements.lock", "requirements-dev.lock"):
            run(
                PYTHON,
                "-I",
                "-m",
                "pip",
                "--isolated",
                "install",
                "--quiet",
                "--disable-pip-version-check",
                "--dry-run",
                "--ignore-installed",
                "--only-binary=:all:",
                "--require-hashes",
                *wheel_source(),
                "-r",
                lock,
                cwd=src,
            )
        for req in ("requirements.txt", "requirements-dev.in"):
            run(
                PYTHON,
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--dry-run",
                "--quiet",
                "-r",
                req,
                cwd=src,
            )
    if full and src != ROOT:
        run(PYTHON, "-I", "-m", "compileall", "-q", ".", cwd=src)
    else:
        run(PYTHON, "-I", "-m", "compileall", "-q", *files, cwd=src)
    run(PYTHON, "-I", "-m", "ruff", "format", "--check", *files, cwd=src)
    run(PYTHON, "-I", "-m", "ruff", "check", *files, cwd=src)
    # pyodbc ships a top-level stub without a package-level py.typed marker.
    stub = LOCAL / "stubs" / "pyodbc.pyi"
    stub.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(site / stub.name, stub)
    run(PYTHON, "-I", "-m", "mypy", "--cache-dir", LOCAL / "mypy", *files, stub, cwd=src)
    run(PYTHON, "-I", "-m", "pytest", "-q", *targets, cwd=src)
    if full:
        deps = audit(site, LOCAL / "audit.json")
        runtime = locked(src, "requirements.lock")
        print(
            f"Audit passed for {len(runtime)} runtime and {len(deps) - len(runtime)} development packages."
        )


def conditions():
    # Include host dependencies that do not live in the Python lock.
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\ODBC\ODBCINST.INI\ODBC Driver 18 for SQL Server"
    ) as key:
        driver = Path(winreg.QueryValueEx(key, "Driver")[0])
    return {
        "platform": platform.platform(),
        "python": sys.version,
        "executable": PYTHON,
        "checker_sha256": sha256(Path(__file__)),
        "git": git("--version"),
        "odbc18_sha256": sha256(driver),
        "localdb": subprocess.check_output(["SqlLocalDB", "versions"])
        .decode(errors="replace")
        .strip(),
        "packages": packages(Path(sys.prefix) / "Lib" / "site-packages"),
    }


def verify(commit, *, reuse):
    path = LOCAL / "checks" / (commit + ".json")
    env = conditions()
    if reuse and path.exists():
        prior = json.loads(path.read_text(encoding="utf-8"))
        if (
            prior.get("commit") == commit
            and prior.get("conditions") == env
            and 0 <= time.time() - prior["passed_at"] < 86400
        ):
            print("Reusing full validation for", commit)
            return prior
    path.unlink(missing_ok=True)
    with snapshot(commit) as src:
        inspect_tree(src)
    proof = {"commit": commit, "conditions": env, "passed_at": time.time()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return proof


def require_ancestor(older, newer):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=ROOT)
    if result.returncode:
        raise SystemExit("Remote history differs. Fetch, integrate locally and verify again.")


def check_push(remote):
    updates = [line.split() for line in sys.stdin if line.strip()]
    if not updates:
        return
    main = git("ls-remote", "--exit-code", remote, "refs/heads/main").split()[0]
    for _, oid, dest, prior in updates:
        if not oid.strip("0"):
            raise SystemExit("Ref deletion needs a separate review")
        commit = git("rev-parse", "--verify", oid + "^{commit}")
        if dest == "refs/heads/main" and main != prior:
            raise SystemExit("Remote main changed during push")
        require_ancestor(main, commit)
        if prior.strip("0"):
            require_ancestor(prior, commit)
        print(f"Checking outgoing {commit} -> {dest}", flush=True)
        verify(commit, reuse=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=("changed", "staged", "full", "push"), default="changed", nargs="?"
    )
    parser.add_argument("remote", nargs="?", default="origin")
    args = parser.parse_args()
    if args.mode == "push":
        check_push(args.remote)
        return
    if args.mode == "full":
        if git("status", "--porcelain"):
            raise SystemExit("Commit or set aside working changes before verifying HEAD")
        verify(git("rev-parse", "HEAD"), reuse=False)
        return
    staged = args.mode == "staged"
    paths = changed_paths(staged)
    if staged:
        with snapshot(git("write-tree")) as src:
            inspect_tree(src, paths)
    else:
        inspect_tree(ROOT, paths)


if __name__ == "__main__":
    main()
