"""Named, bounded downloads. Reuse the signed snapshot rather than rebuilding past decisions."""

import csv
import hashlib
import io
import json
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import islice
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied
from django.http import FileResponse, HttpResponse
from django.utils import timezone

from desk.close_document import render_close
from desk.models import Membership
from desk.services.base import Invalid, active_members, audit, require, workspace


def attachment(blob, media, name):
    response = HttpResponse(blob, content_type=media)
    response["Content-Disposition"] = 'attachment; filename="sangam-' + name + '"'
    return response


def clean(value):
    if value is None:
        return ""
    if isinstance(value, (int, Decimal)):
        return str(value)
    s = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if s.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + s
    return s


def amt(value):
    if value is not None:
        return Decimal(value).scaleb(-2)


EXPORT_LIMIT = 10_000


def check_export_limit(actor):
    from desk.models import Audit

    if (
        Audit.objects.filter(
            site=actor.site,
            kind__startswith="export.",
            actor=actor,
            created__gte=timezone.now() - timezone.timedelta(hours=1),
        ).count()
        >= 20
    ):
        import logging

        logging.getLogger("sangam").warning('{"event":"export_limit"}')
        raise Invalid(
            "Hourly export limit reached. Notify your finance lead if this was unexpected."
        )


@dataclass
class PreparedExport:
    """Build from one read snapshot. Commit a fresh authorization and audit before release."""

    actor: Membership
    kind: str
    count: int
    target: object
    extra: dict
    id: UUID = field(default_factory=uuid4)
    created: datetime = field(default_factory=timezone.now)
    response: HttpResponse | FileResponse | None = None

    def release(self):
        if self.response is None:
            raise RuntimeError("An incomplete download cannot be released.")
        try:
            with workspace(self.actor.site, write=True):
                actor = (
                    active_members()
                    .filter(
                        pk=self.actor.pk,
                        site=self.actor.site,
                        user_id=self.actor.user_id,
                        version=self.actor.version,
                    )
                    .first()
                )
                if not actor:
                    raise PermissionDenied
                require(actor)
                check_export_limit(actor)
                audit(
                    actor,
                    "export." + self.kind,
                    self.target,
                    "Authorized " + self.kind.replace("_", " ") + " for named finance use.",
                    {
                        **self.extra,
                        "export_id": str(self.id),
                        "count": self.count,
                        "recipient": self.actor.name,
                        "prepared": self.created.isoformat(),
                    },
                )
        except Exception:
            self.response.close()
            raise
        self.response["X-Export-ID"] = str(self.id)
        return self.response


def check_row_limit(count):
    if count > EXPORT_LIMIT:
        raise Invalid("Export up to 10,000 rows at a time. Select a smaller period or one payer.")


def csv_records(event, header, rows):
    # Emit a BOM on each independent sheet. Quoting and spreadsheet protection
    # are applied to every string, including recipient and site labels.
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow([*header, "site_id", "site", "prepared_for", "export_id", "exported_ist"])
    yield ("\ufeff" + buf.getvalue()).encode("utf-8")
    water = [
        str(event.actor.site_id),
        clean(event.actor.site.name),
        clean(event.actor.name),
        str(event.id),
        timezone.localtime(event.created).isoformat(timespec="seconds"),
    ]
    for row in rows:
        buf.seek(0)
        buf.truncate()
        writer.writerow([*(clean(v) for v in row), *water])
        yield buf.getvalue().encode("utf-8")


def action_archive(event, header, rows):
    """Write bounded parts without materializing the full queue or any persistent file."""
    spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    parts = []
    remaining = event.count
    stream = iter(rows)
    try:
        with zipfile.ZipFile(
            spool, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as archive:
            while remaining:
                name = f"actions-{len(parts) + 1:04d}.csv"
                count = min(EXPORT_LIMIT, remaining)
                checksum = hashlib.sha256()
                with archive.open(name, "w") as out:
                    written = 0
                    for data in csv_records(event, header, islice(stream, count)):
                        out.write(data)
                        checksum.update(data)
                        written += 1
                if written != count + 1:
                    raise Invalid("The handoff is incomplete. Reopen Reports and try again.")
                parts.append({"file": name, "rows": count, "sha256": checksum.hexdigest()})
                remaining -= count
            if next(stream, None) is not None:
                raise Invalid("The handoff changed. Reopen Reports and try again.")
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format": 1,
                        "site_id": str(event.actor.site_id),
                        "export_id": str(event.id),
                        "prepared": event.created.isoformat(),
                        "rows": event.count,
                        "parts": parts,
                        "handoff": event.extra["digest"],
                    },
                    indent=2,
                )
                + "\n",
            )
        spool.seek(0)
        return FileResponse(
            spool, as_attachment=True, filename="sangam-actions.zip", content_type="application/zip"
        )
    except Exception:
        spool.close()
        raise


def sheet(actor, kind, header, rows, extra, *, count=None):
    count = len(rows) if count is None else count
    event = PreparedExport(actor, kind, count, actor.site, extra)
    if kind == "actions" and count > EXPORT_LIMIT:
        event.response = action_archive(event, header, rows)
    else:
        check_row_limit(count)
        content = list(csv_records(event, header, rows))
        if len(content) != count + 1:
            raise Invalid("The export changed. Reopen Reports and try again.")
        event.response = attachment(b"".join(content), "text/csv; charset=utf-8", kind + ".csv")
    return event


def close_pdf(actor, close, *, defer=False):
    snap = close.snapshot
    event = PreparedExport(actor, "close", len(snap["lines"]), close, {"digest": close.digest})
    event.response = attachment(
        render_close(close, actor, event.id, event.created),
        "application/pdf",
        "close-" + snap["advice"] + ".pdf",
    )
    return event if defer else event.release()
