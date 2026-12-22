"""Check tracked content without printing any file contents or matched values."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = {"examples/advice.csv", "examples/bank.csv"}
BINARY = {".ttf", ".woff2", ".png"}
INVENTORY = {"pyproject.toml", "uv.lock", "requirements.txt", "sbom.cdx.json"}
# This check also runs under the CI host's Python before the project environment exists.
INVENTORY_ERRORS = (ValueError, KeyError, TypeError, AttributeError)
PRIVATE = re.compile(
    r"(^|/)(\.env(?:\.|$)|\.demo|\.aws|\.venv|\.cache|\.pytest_cache|\.ruff_cache|"
    r"__pycache__|local-artifacts|staticfiles|artifacts|uploads|secrets|private|backups|"
    r"exports|logs|data|node_modules|test-results|playwright-report|\.codex|\.agents|"
    r"\.gemini|\.idea|\.vscode)(?:/|$)"
    r"|(^|/)(audit|pilot)(?:\.[^/]+)?$"
    r"|(?:credentials?|secrets?)[^/]*\.json$|(?:enrollment|invite)[^/]*\.txt$"
    r"|\.(?:pem|key|p12|pfx|jks|kdbx|pgpass|sqlite\d*|db|dump|sql|bak|xls\w*|pdf|log|har|"
    r"trace|zip|tgz|tar|gz|jsonl|pyc)$",
    re.IGNORECASE,
)
MARKERS = {
    "home directory": re.compile(
        r"(?:[A-Za-z]:[\\/]+Users[\\/]+|file[:]/+|/(?:home|Users)/)[^/\s\\]+", re.I
    ),
    "private key block": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    "environment file": re.compile(r"(^|/)\.env(?:\.|$)", re.I),
}


def index():
    data = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    result = {}
    for record in data.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        mode, oid, stage = meta.split()
        if mode not in (b"100644", b"100755") or stage != b"0":
            raise ValueError(
                "Remove unmerged files, symlinks or nested repositories from this release."
            )
        result[name.decode("utf-8")] = oid
    if "manage.py" not in result or "uv.lock" not in result:
        raise ValueError("Run this check with the complete source tree staged.")
    return result


def check_files(files):
    problems = []
    inventory = {}
    objects = subprocess.run(
        ["git", "cat-file", "--batch"],
        input=b"\n".join(files.values()) + b"\n",
        cwd=ROOT,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout
    offset = 0
    for path in files:
        end = objects.index(b"\n", offset)
        oid, kind, size = objects[offset:end].split()
        if kind != b"blob" or oid != files[path]:
            raise ValueError("Unexpected type or object in the Git index.")
        offset = end + 1
        data = objects[offset : offset + int(size)]
        offset += len(data) + 1
        suffix = PurePosixPath(path).suffix.lower()
        if (
            PRIVATE.search(path)
            or MARKERS["environment file"].search(path)
            or (suffix == ".csv" and path not in SAMPLES)
        ):
            problems.append(f"{path} is outside the publication boundary")
        if suffix in BINARY:
            if not path.startswith(("desk/fonts/", "static/fonts/", "docs/images/")):
                problems.append(f"{path} is an unreviewed binary")
            continue
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            problems.append(f"{path} is an unrecognized binary")
            continue
        if path in INVENTORY:
            inventory[path] = text
        if "\0" in text:
            problems.append(f"{path} has binary content")
        for key in ("home directory", "private key block"):
            match = MARKERS[key].search(text)
            if match:
                line = text.count("\n", 0, match.start()) + 1
                problems.append(f"{path}:{line} contains a {key}")
        if suffix == ".md":
            for link in re.findall(r"!?\[[^\]]*]\(([^)\s]+)\)", text):
                if link.startswith(("https://", "http://", "#", "mailto:")):
                    continue
                target = (ROOT / path).parent / link.split("#", 1)[0]
                resolved = target.resolve()
                if (
                    not resolved.is_relative_to(ROOT)
                    or resolved.relative_to(ROOT).as_posix() not in files
                ):
                    problems.append(f"{path} has a broken or private local link")
    try:
        problems.extend(check_inventory(inventory))
    except INVENTORY_ERRORS:
        problems.append("Cannot read the staged project, lockfile or CycloneDX inventory.")
    return problems


def check_inventory(inventory):
    missing = INVENTORY.difference(inventory)
    if missing:
        return [f"Missing staged inventory file {path}" for path in sorted(missing)]
    project = tomllib.loads(inventory["pyproject.toml"])["project"]
    lock = tomllib.loads(inventory["uv.lock"])
    sbom = json.loads(inventory["sbom.cdx.json"])
    component = sbom["metadata"]["component"]
    packages = {(v["name"].lower(), v["version"]) for v in sbom["components"]}
    requirements = inventory["requirements.txt"]
    pinned = {
        (name.lower(), version)
        for name, version in re.findall(r"^([a-zA-Z0-9._-]+)==([^ \\;\n]+)", requirements, re.M)
    }
    locked = {(p["name"].lower(), p.get("version")) for p in lock["package"]}
    roots = [p for p in lock["package"] if p["source"].get("virtual") == "."]
    if (
        packages != pinned
        or not pinned
        or not pinned.issubset(locked)
        or len(roots) != 1
        or any(project[k] != component[k] or project[k] != roots[0][k] for k in ("name", "version"))
    ):
        return ["Regenerate the runtime requirements and CycloneDX inventory from uv.lock."]
    return []


def main():
    files = index()
    problems = check_files(files)
    if problems:
        for issue in problems:
            print(issue, file=sys.stderr)
        return 1
    print(
        f"Checked {len(files)} staged files, local documentation links and the runtime inventory."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
