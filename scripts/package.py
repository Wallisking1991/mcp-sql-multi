"""Build and smoke-test a local ZIP from the specified, checked-out commit."""

import argparse
import json
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from check import (
    EXAMPLES,
    LOCAL,
    PYTHON,
    ROOT,
    SOURCES,
    audit,
    check_dependencies,
    git,
    require_ancestor,
    run,
    sha256,
    snapshot,
    verify,
    wheel_source,
)

FILES = (
    *SOURCES,
    *EXAMPLES,
    "requirements.txt",
    "requirements.lock",
    "README.md",
    "GUIDE.zh-CN.md",
    "LICENSE",
)


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def verify_zip(archive, src, tmp, output):
    app = tmp / "unpacked"
    with zipfile.ZipFile(archive) as z:
        if z.namelist() != list(FILES) or z.testzip():
            raise SystemExit("Unexpected or corrupt ZIP contents")
        z.extractall(app)
    for name in FILES:
        if sha256(app / name) != sha256(src / name):
            raise SystemExit(f"ZIP differs from commit: {name}")
    env = tmp / "runtime"
    python = env / "Scripts" / "python.exe"
    run(PYTHON, "-I", "-m", "venv", "--without-pip", env)
    # Seed pip from the same hashed wheel as the verified development environment.
    pins = (src / "requirements-dev.lock").read_text(encoding="utf-8").replace("\\\n", " ")
    pip_pin = next(line for line in pins.splitlines() if line.startswith("pip=="))
    seed = tmp / "pip.lock"
    seed.write_text(pip_pin + "\n", encoding="utf-8")
    run(
        PYTHON,
        "-I",
        "-m",
        "pip",
        "--isolated",
        "--python",
        python,
        "install",
        "--disable-pip-version-check",
        "--quiet",
        "--only-binary=:all:",
        "--require-hashes",
        "--no-compile",
        *wheel_source(),
        "-r",
        seed,
        "-r",
        app / "requirements.lock",
        cwd=tmp,
    )
    run(python, "-I", "-m", "pip", "check", cwd=tmp)
    site = env / "Lib" / "site-packages"
    installed = check_dependencies(src, site, development=False)
    audit(site, output / "runtime-audit.json")
    run(python, "-I", "-B", src / "tests" / "integration" / "smoke.py", "all", app, cwd=tmp)
    return installed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("rehearse", "formal"))
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    commit = git("rev-parse", "--verify", "--end-of-options", args.commit + "^{commit}")
    if git("status", "--porcelain") or commit != git("rev-parse", "HEAD"):
        raise SystemExit("Check out the specified commit and keep the working tree clean")
    if args.mode == "formal":
        run("git", "fetch", "--no-tags", "origin", "refs/heads/main")
        require_ancestor(commit, git("rev-parse", "FETCH_HEAD"))
    proof = verify(commit, reuse=args.mode == "rehearse")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    output = ROOT / "dist" / commit / args.mode / stamp
    output.mkdir(parents=True)
    filename = f"mcp-sql-multi-{commit[:12]}-{args.mode}.zip"
    with snapshot(commit) as src, tempfile.TemporaryDirectory(dir=LOCAL) as temp:
        tmp = Path(temp)
        candidate = tmp / filename
        with zipfile.ZipFile(candidate, "x") as z:
            for name in FILES:
                z.writestr(
                    zipfile.ZipInfo(name),
                    (src / name).read_bytes(),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
        installed = verify_zip(candidate, src, tmp, output)
        digest = sha256(candidate)
        write_json(
            output / "verification.json",
            {
                "full_check": proof,
                "installed": installed,
                "archive": "verified",
                "checks": [
                    "file allowlist and hashes",
                    "pip check",
                    "installed dependency audit",
                    "MCP stdio",
                    "isolated LocalDB",
                ],
                "unverified": ["remote SQL and Entra sign-in", "other OS and Python versions"],
            },
        )
        write_json(
            output / "manifest.json",
            {
                "commit": commit,
                "mode": args.mode,
                "created_utc": stamp,
                "target": "Windows x86-64, CPython 3.15, ODBC Driver 18",
                "tools": proof["conditions"],
                "file": filename,
                "sha256": digest,
                "requirements_sha256": sha256(src / "requirements.lock"),
            },
        )
        (output / "SHA256SUMS").write_text(f"{digest}  {filename}\n", encoding="ascii")
        candidate.rename(output / filename)
        print("Verified", output / filename, digest)


if __name__ == "__main__":
    main()
