import json
import os
import secrets

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from psycopg import sql

from desk.management.commands.prepare_release import provision
from sangam.database import credentials, managed_db


def test_config_is_scoped_to_known_rds_endpoints():
    credential = json.dumps({"username": "sangam_app", "password": secrets.token_urlsafe(40)})
    for region in ("ap-south-1", "ap-south-2"):
        endpoint = f"db.example.{region}.rds.amazonaws.com"
        data = managed_db(
            {"SANGAM_DB_SECRET": credential, "SANGAM_DB_HOST": endpoint, "AWS_REGION": region}
        )
        assert data["HOST"] == endpoint and data["USER"] == "sangam_app"
        assert data["OPTIONS"]["sslmode"] == "verify-full"
        assert data["OPTIONS"]["sslrootcert"].endswith(region + ".crt")
        with pytest.raises(ImproperlyConfigured):
            managed_db(
                {
                    "SANGAM_DB_SECRET": credential,
                    "SANGAM_DB_HOST": endpoint + ".invalid",
                    "AWS_REGION": region,
                }
            )
    for bad in (None, "invalid", "{}", "[]", '{"username":"app","password":"short"}'):
        with pytest.raises(ImproperlyConfigured):
            credentials(bad)


@pytest.mark.django_db(transaction=True)
def test_owner_only_release_bootstrap():
    with pytest.raises(CommandError, match="isolated"):
        call_command("prepare_release")
    with transaction.atomic(), connection.cursor() as c:
        name = "qa_" + secrets.token_hex(6)
        provision(c, name, secrets.token_urlsafe(32))
        c.execute(
            "SELECT rolcanlogin,rolsuper,rolcreaterole,rolcreatedb,rolbypassrls FROM pg_roles WHERE rolname=%s",
            [name],
        )
        assert c.fetchone() == (True, False, False, False, False)
        c.execute(sql.SQL("GRANT pg_read_all_settings TO {}").format(sql.Identifier(name)))
        with pytest.raises(CommandError, match="inherited"):
            provision(c, name, secrets.token_urlsafe(32))
        transaction.set_rollback(True)


@pytest.mark.django_db(transaction=True)
def test_owner_cannot_be_granted_runtime_rights():
    with connection.cursor() as cursor:
        cursor.execute("select current_user")
        name = cursor.fetchone()[0]
        with pytest.raises(CommandError, match="unprivileged"):
            provision(cursor, name, os.urandom(32).hex())
