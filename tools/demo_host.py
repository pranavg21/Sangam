"""One-command POSIX workstation demo with a private synthetic PostgreSQL cluster."""

import argparse
import fcntl
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

import psycopg
from psycopg import sql


def serve(args):
    if os.getuid() == 0 or not 1024 <= args.port <= 65535:
        raise SystemExit("Run as a regular OS user on an unprivileged port.")
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    bin_path = args.pg_bin or Path(shutil.which("pg_ctl") or "pg_ctl").parent
    pg_ctl = str((bin_path / "pg_ctl").resolve())
    initdb = str((bin_path / "initdb").resolve())
    if not Path(pg_ctl).is_file() or not Path(initdb).is_file():
        raise SystemExit("Install PostgreSQL 17 and pass --pg-bin with its bin directory.")
    os.umask(0o077)
    state = root / ".demo"
    if state.is_symlink() or len(os.fsencode(state)) > 82:
        raise SystemExit("Use a shorter checkout path and a private .demo directory.")
    state.mkdir(mode=0o700, exist_ok=True)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise SystemExit("The local .demo directory must be private to your account.")
    cluster = state / "cluster"
    lock = (state / "instance.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PG", "SANGAM_", "DJANGO_", "GUNICORN_", "AWS_", "DATABASE_URL"))
    }
    env.update(
        SANGAM_MODE="demo",
        DJANGO_SECRET_KEY=secrets.token_urlsafe(64),
        SANGAM_ORIGIN=f"http://localhost:{args.port}",
        SANGAM_EXTRA_HOSTS="",
    )

    def run(*cmd):
        subprocess.run(cmd, check=True, env=env)

    if not (cluster / "PG_VERSION").exists():
        run(
            initdb,
            "-D",
            str(cluster),
            "-U",
            "demo_owner",
            "--auth-local=trust",
            "--auth-host=reject",
            "--encoding=UTF8",
            "--locale=C",
        )
    if cluster.is_symlink():
        raise SystemExit("The demonstration cluster must reside inside .demo.")
    # A private Unix socket is accessible only to this OS user. No database TCP listener.
    running = (
        subprocess.run(
            [pg_ctl, "-D", str(cluster), "status"], env=env, capture_output=True
        ).returncode
        == 0
    )
    if not running:
        run(
            pg_ctl,
            "-D",
            str(cluster),
            "-l",
            str(state / "postgres.log"),
            "-o",
            "-h '' -k "
            + shlex.quote(str(state))
            + " -p 5448 -c jit=off -c shared_buffers=48MB -c log_min_error_statement=panic",
            "start",
        )

    def url(role):
        return f"postgresql://{role}@/postgres?" + urlencode({"host": str(state), "port": 5448})

    try:
        env["DATABASE_URL"] = url("demo_owner")
        with psycopg.connect(env["DATABASE_URL"]) as conn:
            for role in ("sangam_app", "sangam_ops"):
                if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role]).fetchone():
                    conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        for command in (
            ("migrate", "--noinput", "--verbosity", "0"),
            ("grant_runtime", "--operations"),
            ("seed_demo",),
        ):
            run(sys.executable, "manage.py", *command)
        env["DATABASE_URL"] = url("sangam_ops")
        run(sys.executable, "manage.py", "check_integrity", "--housekeeping")
        env["DATABASE_URL"] = url("sangam_app")
        print(f"Sangam demo · http://localhost:{args.port}/ · Fictional data only", flush=True)
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "gunicorn",
                "sangam.wsgi:application",
                "--bind",
                f"127.0.0.1:{args.port}",
                "--no-control-socket",
                "--workers",
                "2",
                "--threads",
                "3",
                "--keep-alive",
                "75",
                "--timeout",
                "60",
            ],
            env=env,
        )

        def forward(signum, frame):
            if server.poll() is None:
                server.send_signal(signum)

        signal.signal(signal.SIGTERM, forward)
        signal.signal(signal.SIGINT, forward)
        return server.wait()
    finally:
        if not running:
            run(pg_ctl, "-D", str(cluster), "-m", "fast", "stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--port", type=int, default=3000)
    sys.exit(serve(parser.parse_args()))
