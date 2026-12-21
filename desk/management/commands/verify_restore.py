"""Verify a fenced restore against a separately authenticated set of archived chain heads."""

import json
import re
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from desk.models import Audit, Site
from desk.services.assurance import FACT_SCHEMA, verify
from desk.services.base import workspace


def manifest(path):
    rows = {}
    try:
        for raw in Path(path).read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            row = json.loads(raw)
            if row.get("event") == "integrity_complete":
                continue
            key = UUID(row["site"])
            if (
                key in rows
                or row["errors"] != {}
                or type(row["sequence"]) is not int
                or row["sequence"] < 1
            ):
                raise ValueError
            if not re.fullmatch("[0-9a-f]{64}", row["digest"]) or not isinstance(
                row["counts"], dict
            ):
                raise ValueError
            if row.get("fact_schema") != FACT_SCHEMA or not re.fullmatch(
                "[0-9a-f]{64}", row.get("financial_digest", "")
            ):
                raise CommandError(
                    "A current financial manifest is required. Verify older backups with the matching release before upgrading."
                )
            rows[key] = row
        if not rows:
            raise ValueError
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
        raise CommandError("Use one independently verified, clean JSON report per site.") from error
    return rows


class Command(BaseCommand):
    help = (
        "Check an isolated, fenced restore against trusted JSON lines. Never changes stored data."
    )

    def add_arguments(self, parser):
        parser.add_argument("--manifest", required=True)
        parser.add_argument(
            "--allow-later",
            action="store_true",
            help="Allow a later history only if the archived prefix matches.",
        )

    def handle(self, **kwargs):
        if settings.PRODUCTION:
            with connection.cursor() as c:
                c.execute("SELECT current_user")
                if c.fetchone()[0] != settings.OPERATIONS_ROLE:
                    raise CommandError("Use the independently controlled verification role.")
        old = manifest(kwargs["manifest"])
        sites = Site.objects.filter(active=True, organisation__synthetic=settings.DEMO).in_bulk()
        if sites.keys() != old.keys():
            raise CommandError("Active site roster differs from the independent manifest.")
        extensions = 0
        for key, site in sites.items():
            known = old[key]
            with workspace(site, snapshot=not connection.in_atomic_block, timeout_ms=120000):
                result = verify(site)
                if result["errors"]:
                    raise CommandError("Internal verification failed. Keep all writers fenced.")
                if result["sequence"] == known["sequence"]:
                    if result["digest"] != known["digest"] or result["counts"] != known["counts"]:
                        raise CommandError("Digest or counts differ from the independent report.")
                    if result["financial_digest"] != known["financial_digest"]:
                        raise CommandError("Financial facts differ from the independent report.")
                elif (
                    kwargs["allow_later"]
                    and result["sequence"] > known["sequence"]
                    and Audit.objects.filter(
                        site=site, order=known["sequence"], digest=known["digest"]
                    ).exists()
                ):
                    extensions += 1
                else:
                    raise CommandError(
                        "The trusted history is missing, divergent or at another point in time."
                    )
        self.stdout.write(
            json.dumps(
                {
                    "event": "restored_history_verified",
                    "sites": len(sites),
                    "later_histories_requiring_reconciliation": extensions,
                }
            )
        )
