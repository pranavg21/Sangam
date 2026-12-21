"""Isolated Compose demo only. Provision random credentials without granting the web role ownership."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg import sql

OWNER = Path("/demo-owner")
WEB = Path("/demo-worker")


def ensure(path):
    if not path.exists():
        with path.open("x", encoding="ascii") as out:
            out.write(secrets.token_urlsafe(64))
        path.chmod(0o444)


def prepare():
    os.environ["DATABASE_URL"] = (
        f"postgresql://operator:{(OWNER / 'password').read_text()}@db/sangam"
    )
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection, connection.cursor() as c:
        for name in ("sangam_app", "sangam_ops"):
            exists = c.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone()
            if not exists:
                statement = sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(name),
                    sql.Literal(
                        (
                            WEB / "password" if name == "sangam_app" else OWNER / "operations"
                        ).read_text()
                    ),
                )
                c.execute(statement)
    for command in [("migrate", "--noinput"), ("grant_runtime", "--operations"), ("seed_demo",)]:
        subprocess.run([sys.executable, "manage.py", *command], check=True)
    os.environ["DATABASE_URL"] = (
        f"postgresql://sangam_ops:{(OWNER / 'operations').read_text()}@db/sangam"
    )
    subprocess.run([sys.executable, "manage.py", "check_integrity", "--housekeeping"], check=True)


def main():
    if os.getenv("SANGAM_MODE") != "demo" or os.environ.get("DATABASE_URL"):
        raise SystemExit("Use only within the bundled demo network.")
    job = sys.argv[1]
    if job == "keys":
        for target in (OWNER / "password", OWNER / "operations", WEB / "password", WEB / "signing"):
            ensure(target)
        return
    os.environ["DJANGO_SECRET_KEY"] = (WEB / "signing").read_text()
    if job == "prepare":
        prepare()
    elif job == "web":
        os.environ["DATABASE_URL"] = (
            f"postgresql://sangam_app:{(WEB / 'password').read_text()}@db/sangam"
        )
        os.execvp(
            "gunicorn",
            [
                "gunicorn",
                "sangam.wsgi:application",
                "--no-control-socket",
                "--bind",
                "0.0.0.0:3000",
                "--workers",
                "2",
                "--threads",
                "3",
                "--keep-alive",
                "75",
                "--timeout",
                "60",
                "--worker-tmp-dir",
                "/tmp",
            ],
        )
    else:
        raise SystemExit("Unrecognized demo role.")


if __name__ == "__main__":
    main()
