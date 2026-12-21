"""Parse RDS secrets without putting passwords into a connection URI or command line."""

import json
import re
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured


def credentials(secret):
    try:
        obj = json.loads(secret)
        name, password = obj["username"], obj["password"]
        if (
            not isinstance(password, str)
            or len(password) < 24
            or not re.fullmatch(r"[a-z][a-z0-9_]{2,55}", name)
        ):
            raise ValueError
        return name, password
    except ValueError, TypeError, KeyError:
        raise ImproperlyConfigured("A valid database login secret is required.") from None


def managed_db(env):
    host = env.get("SANGAM_DB_HOST", "")
    region = env.get("AWS_REGION", "ap-south-1")
    if region not in ("ap-south-1", "ap-south-2") or not re.fullmatch(
        r"[a-z0-9.-]+\." + re.escape(region) + r"\.rds\.amazonaws\.com", host
    ):
        raise ImproperlyConfigured("Use the verified endpoint for the selected RDS region.")
    ca = Path(__file__).resolve().parents[1] / "ops" / "certs" / (region + ".crt")
    if not ca.is_file():
        raise ImproperlyConfigured("The RDS trust bundle is missing.")
    username, password = credentials(env.get("SANGAM_DB_SECRET", ""))
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "sangam",
        "HOST": host,
        "PORT": 5432,
        "USER": username,
        "PASSWORD": password,
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"sslmode": "verify-full", "sslrootcert": str(ca), "connect_timeout": 5},
    }
