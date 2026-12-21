import json
import logging
import os
import time
from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, connection
from django.utils import timezone

from desk.models import AuthLog, Enrollment, Site, Throttle
from desk.services.assurance import verify
from desk.services.base import workspace

logger = logging.getLogger("sangam")


def archive(report):
    """Write once per run. The archive account supplies the retention policy and verification process."""
    import boto3
    from botocore.config import Config

    bucket = os.environ["SANGAM_EVIDENCE_BUCKET"]
    key = os.environ["SANGAM_EVIDENCE_KEY"]
    account = os.environ["SANGAM_EVIDENCE_ACCOUNT"]
    days = int(os.environ["SANGAM_LOCK_DAYS"])
    if not (1 <= days <= 3650):
        raise CommandError("Resolve the authorised object retention period first.")
    client = boto3.client(
        "s3",
        region_name=os.environ.get("AWS_REGION", "ap-south-1"),
        config=Config(
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )
    stamp = timezone.now()
    document = json.dumps(report, sort_keys=True, separators=(",", ":")).encode("ascii")
    client.put_object(
        Bucket=bucket,
        ExpectedBucketOwner=account,
        Key=f"digests/{report['site']}/{stamp:%Y/%m/%d/%H%M%S%f}.json",
        Body=document,
        ContentType="application/json",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=key,
        IfNoneMatch="*",
        ChecksumAlgorithm="SHA256",
        ObjectLockMode="COMPLIANCE",
        ObjectLockRetainUntilDate=stamp + timedelta(days=days),
    )


def _write_site(site, **updates):
    for attempt in range(3):
        try:
            with workspace(site, write=True):
                Site.objects.filter(pk=site.pk).update(**updates)
            return
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def check_site(site, *, publish=False):
    with workspace(site, snapshot=not connection.in_atomic_block, timeout_ms=120000):
        result = verify(site)
    now = timezone.now()
    if result["errors"]:
        _write_site(site, frozen=True)
    else:
        _write_site(site, last_integrity=now)
    if publish:
        archive(result)
        _write_site(site, last_digest=now)
    return result


class Command(BaseCommand):
    help = "Recompute each site from the original facts. Freeze and alert on any unexplained difference."

    def add_arguments(self, p):
        p.add_argument("--site", type=str)
        p.add_argument("--publish", action="store_true")
        p.add_argument("--housekeeping", action="store_true")

    def handle(self, **options):
        if options["publish"] and not settings.PRODUCTION:
            raise CommandError("Evidence publication is never enabled for demo or test.")
        if settings.PRODUCTION:
            with connection.cursor() as c:
                c.execute("SELECT current_user")
                if c.fetchone()[0] != settings.OPERATIONS_ROLE:
                    raise CommandError("Use the dedicated job role.")
        sites = Site.objects.filter(active=True, organisation__synthetic=settings.DEMO)
        if options["site"]:
            sites = sites.filter(pk=options["site"])
            if not sites.exists():
                raise CommandError("Unknown active site.")
        failed = 0
        for site in sites:
            try:
                result = check_site(site, publish=options["publish"])
            except Exception as exc:
                logger.error(
                    json.dumps(
                        {
                            "event": "integrity_incomplete",
                            "site": str(site.pk),
                            "class": type(exc).__name__,
                        }
                    )
                )
                failed += 1
                continue
            if result["errors"]:
                logger.error(
                    json.dumps(
                        {
                            "event": "integrity_failed",
                            "site": str(site.pk),
                            "counts": result["errors"],
                        }
                    )
                )
                failed += 1
            if not settings.PRODUCTION:
                self.stdout.write(json.dumps(result))
        if options["housekeeping"]:
            now = timezone.now()
            Session.objects.filter(expire_date__lte=now).delete()
            Enrollment.objects.filter(expires__lte=now).delete()
            Throttle.objects.filter(start__lt=now - timedelta(hours=1)).delete()
            AuthLog.objects.filter(created__lt=now - timedelta(days=365)).delete()
        if failed:
            raise CommandError(
                "Alert the incident lead. A verification or archival operation failed."
            )
        self.stdout.write(
            json.dumps(
                {
                    "event": "integrity_complete",
                    "sites": sites.count(),
                    "archive": options["publish"],
                }
            )
        )
