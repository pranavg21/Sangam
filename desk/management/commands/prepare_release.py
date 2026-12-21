"""One-off owner task, separate from both the web and evidence tasks."""

import os

import psycopg
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from psycopg import sql

from desk.management.commands.grant_runtime import check_role
from sangam.database import credentials


def provision(cursor, name, password):
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [name])
    if not cursor.fetchone():
        cursor.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(name)))
    check_role(name, cursor)
    cursor.execute(
        "SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=%s)",
        [name],
    )
    if cursor.fetchone():
        raise CommandError("Application roles must have no inherited role memberships.")
    # Only send the verifier to PostgreSQL. Never include the raw secret in DDL.
    verifier = connection.connection.pgconn.encrypt_password(
        password.encode(), name.encode(), b"scram-sha-256"
    ).decode()
    cursor.execute(
        sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(name), sql.Literal(verifier))
    )


def verify_login(name, password):
    db = settings.DATABASES["default"]
    with psycopg.connect(
        dbname=db["NAME"],
        user=name,
        password=password,
        host=db["HOST"],
        port=db["PORT"],
        sslmode="verify-full",
        sslrootcert=db["OPTIONS"]["sslrootcert"],
        connect_timeout=5,
    ) as conn:
        row = conn.execute("SELECT current_user,(SELECT count(*) FROM desk_line)").fetchone()
        if row != (name, 0):
            raise CommandError("Login or default isolation check failed.")


class Command(BaseCommand):
    help = "Run scoped RDS release migrations, create missing logins and apply least privilege."

    def handle(self, **options):
        if not settings.PRODUCTION or not os.environ.get("SANGAM_DB_SECRET"):
            raise CommandError("Use only the isolated RDS release task.")
        app = credentials(os.environ.get("SANGAM_APP_SECRET", ""))
        jobs = credentials(os.environ.get("SANGAM_JOB_SECRET", ""))
        if (app[0], jobs[0]) != (settings.RUNTIME_ROLE, settings.OPERATIONS_ROLE) or app[0] == jobs[
            0
        ]:
            raise CommandError("Review the two restricted role identities.")
        if connection.settings_dict["USER"] in (app[0], jobs[0]):
            raise CommandError("Use the migration owner.")
        with connection.cursor() as c:
            c.execute("SELECT pg_try_advisory_lock(7134570231)")
            if not c.fetchone()[0]:
                raise CommandError("Another release task is running.")
        try:
            call_command("migrate", interactive=False)
            with transaction.atomic():
                with connection.cursor() as c:
                    for role in (app, jobs):
                        provision(c, *role)
                call_command("grant_runtime", operations=True)
            for role in (app, jobs):
                verify_login(*role)
        finally:
            with connection.cursor() as c:
                c.execute("SELECT pg_advisory_unlock(7134570231)")
        self.stdout.write("Release credentials, migrations and empty unscoped view verified.")
