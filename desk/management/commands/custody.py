"""Offline administration. Requires independently verified authority and a separate operator login."""

import hashlib
import json
import os
import re
import secrets
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from desk import models as m
from desk.services.approval import confirmed_payment, reassign, stale
from desk.services.assurance import verify
from desk.services.base import Invalid, audit, audit_many, workspace
from desk.services.intake import as_uuid, day, token
from desk.services.reviews import clear_deadline, ensure_handoff
from desk.views.auth import protect

TABLES = (
    m.Close,
    m.Approval,
    m.Receipt,
    m.Audit,
    m.Issue,
    m.Coverage,
    m.Allocation,
    m.Line,
    m.Claim,
    m.Run,
    m.Credit,
    m.Rule,
    m.Payer,
    m.Membership,
)


def label(value, maximum=60):
    if (
        not value
        or len(value) > maximum
        or value != value.strip()
        or not value[0].isalpha()
        or not all(
            ch.isalnum() or unicodedata.category(ch).startswith("M") or ch in " &.'-()"
            for ch in value
        )
    ):
        raise CommandError("Use a short name beginning with a letter.")
    return value


def private_destination(path):
    if not path:
        raise CommandError("Provide a new file inside an approved encrypted location.")
    if os.name != "posix":
        raise CommandError(
            "Use a private POSIX filesystem in the isolated administration environment."
        )
    path = Path(path)
    if not path.is_absolute() or not path.parent.is_dir() or path.is_symlink() or path.exists():
        raise CommandError("Specify a new absolute output path.")
    return path


def save_private(path, value):
    """Publish a complete, synced file without replacing an existing path."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sangam-", mode="wb") as out:
        out.write(value)
        out.flush()
        os.fsync(out.fileno())
        os.link(out.name, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def locked_site(site, *, timeout_ms=15000):
    """Take the site write lock before its row, as web requests do. The reverse can deadlock."""
    with workspace(site, write=True, timeout_ms=timeout_ms):
        yield m.Site.objects.select_for_update().get(pk=site.pk)


def event(site, verb, approval, extra=None):
    return audit(
        None,
        "custody." + verb,
        site,
        "Administrative action · " + verb.replace("-", " ") + ".",
        {"authority": approval, **(extra or {})},
    )


def deliver(site, authority, path, raw, receipt, output, *, enrollment=None):
    """Only called after the authorization and snapshot have committed."""
    failed = False
    with transaction.atomic():
        with locked_site(site, timeout_ms=120000) as locked:
            if (
                enrollment
                and not m.Enrollment.objects.filter(
                    pk=enrollment.pk, expires__gt=timezone.now(), user__is_active=True
                ).exists()
            ):
                failed = True
            else:
                try:
                    save_private(path, raw)
                except OSError:
                    failed = True
            if failed:
                if enrollment:
                    m.Enrollment.objects.filter(pk=enrollment.pk).delete()
                event(locked, "delivery_incomplete", authority, {"delivery": receipt})
            else:
                info = {"delivery": receipt}
                if not enrollment:
                    info["sha256"] = hashlib.sha256(raw).hexdigest()
                event(locked, "delivered", authority, info)
    if failed:
        raise CommandError(
            f"Delivery {receipt} could not be confirmed. Reconcile the destination before retrying. "
            "For an invitation, use recover with a new private path."
        )
    output.write(
        "One-time invitation saved. Secure handover is required within 30 minutes."
        if enrollment
        else "SHA-256 " + info["sha256"]
    )


def offboard(site, approval, path, output):
    destination = private_destination(path)
    receipt = str(uuid4())
    event(site, "export", approval, {"delivery": receipt})
    tables = {}
    for table in TABLES:
        rows = list(table.objects.filter(site=site).order_by("pk").values())
        if table is m.Membership:
            for row in rows:
                user = get_user_model().objects.get(pk=row.pop("user_id"))
                row["staff"] = user.get_full_name() or user.username
        tables[table._meta.model_name] = rows
    data = {
        "format": "sangam-1",
        "delivery": receipt,
        "currency": "INR",
        "amount_unit": "paise",
        "timestamps": "ISO 8601",
        "site": {"id": str(site.id), "name": site.name, "account": site.account, "city": site.city},
        "exported": timezone.now(),
        "tables": tables,
    }
    raw = json.dumps(data, cls=DjangoJSONEncoder, sort_keys=True, ensure_ascii=False).encode()
    transaction.on_commit(lambda: deliver(site, approval, destination, raw, receipt, output))


def reconcile_issue(site, authority, issue_id, reference):
    """Repair one identifiable legacy condition. Never edit prior decisions or lift a freeze."""
    issue = m.Issue.objects.filter(site=site, pk=as_uuid(issue_id)).first()
    if not issue:
        raise CommandError("No such issue in this site.")
    changes = []
    if reference:
        if issue.kind != "query" or issue.opening_reference:
            raise CommandError(
                "Only a legacy query missing its opening reference can be identified."
            )
        proof = token(reference, "original query reference")
        if m.Issue.objects.filter(
            site=site, line_id=issue.line_id, kind="query", opening_reference=proof
        ).exists():
            raise CommandError(
                "This reference already belongs to another query. Escalate the duplicate."
            )
        issue.opening_reference = proof
        audit_many(
            site.pk,
            None,
            [
                (
                    "query.identified",
                    issue,
                    "Verified the original query against the external register.",
                    {"opening_reference": proof, "authority": authority},
                )
            ],
        )
        changes.append("opening_reference")
    if (
        issue.kind == "allowance"
        and issue.state == "resolved"
        and issue.outcome == "paid"
        and issue.line.run.status != "void"
        and not confirmed_payment(issue)
    ):
        issue.state, issue.outcome, issue.action = "review", "", "verify"
        issue.next_date = timezone.localdate()
        changes.append("recheck_payment")
    if issue.state != "resolved":
        if ensure_handoff(None, issue):
            changes.append("assignment")
        if issue.rule_id and (issue.rule.superseded_at or "recheck_payment" in changes):
            clear_deadline(None, issue, "Reconfirm the deadline after legacy reconciliation.")
            changes.append("deadline")
    if not changes:
        raise CommandError("No supported legacy correction applies to this issue.")
    if "deadline" not in changes:
        issue.version += 1
        issue.save()
    for pending in m.Approval.objects.filter(site=site, target=issue.pk, state="pending"):
        stale(None, pending, "changed")
    event(site, "reconciled", authority, {"issue": str(issue.pk), "changes": changes})


def expire_site(site, authority, confirmed):
    if (
        site.legal_hold
        or site.active
        or not site.retired_at
        or not site.retain_until
        or site.retain_until >= timezone.localdate()
    ):
        raise CommandError("Site must be retired and past retention without a hold.")
    if str(site.pk) != confirmed:
        raise CommandError("An exact second site identifier is needed.")
    member_ids = [
        str(pk) for pk in m.Membership.objects.filter(site=site).values_list("id", flat=True)
    ]
    users = list(m.Membership.objects.filter(site=site).values_list("user_id", flat=True))
    # The authenticated data owner, never either application role, performs FK-ordered retirement.
    with connection.cursor() as cursor:
        for model in TABLES:
            table = connection.ops.quote_name(model._meta.db_table)
            cursor.execute("DELETE FROM " + table + " WHERE site_id=%s", [site.id])
        cursor.execute("DELETE FROM desk_site WHERE id=%s", [site.id])
    erased_principals = list(member_ids)
    orphans = list(get_user_model().objects.filter(pk__in=users, memberships__isnull=True))
    for user in orphans:
        erased_principals.extend((protect(user.username), protect(str(user.pk))))
        user.delete()
    if erased_principals:
        m.AuthLog.objects.filter(principal__in=erased_principals).delete()
    if not m.Site.objects.filter(organisation_id=site.organisation_id).exists():
        site.organisation.delete()
    m.AuthLog.objects.create(
        principal=protect(str(site.id) + ":" + ":".join(authority)),
        event="retired.workspace.erased",
    )


class Command(BaseCommand):
    help = (
        "Manage verified sites, named accounts, recovery, legal holds, offboarding and retention."
    )

    def add_arguments(self, p):
        p.add_argument(
            "action",
            choices=(
                "site",
                "payer",
                "invite",
                "assign",
                "recover",
                "suspend",
                "handoff",
                "reconcile",
                "hold",
                "release",
                "retire",
                "unfreeze",
                "export",
                "erase",
            ),
        )
        for key in (
            "site",
            "org",
            "organisation",
            "name",
            "city",
            "account",
            "payer",
            "username",
            "first",
            "last",
            "role",
            "out",
            "through",
            "confirm",
            "issue",
            "reference",
        ):
            p.add_argument("--" + key)
        p.add_argument("--proof", required=True)
        p.add_argument("--counterproof", required=True)
        p.add_argument("--hours", type=int)

    def handle(self, **options):
        if settings.DEMO:
            raise CommandError("Demo identities are synthetic and cannot be provisioned.")
        try:
            self.perform(options)
        except Invalid as exc:
            raise CommandError(str(exc)) from exc
        except (m.Organisation.DoesNotExist, m.Site.DoesNotExist, m.Membership.DoesNotExist) as exc:
            raise CommandError("No such hospital or member.") from exc

    @transaction.atomic
    def perform(self, o):
        action = o["action"]
        authority = [token(o["proof"]), token(o["counterproof"])]
        if len(set(authority)) != 2:
            raise CommandError("Record two distinct, independently verified approval references.")
        with connection.cursor() as c:
            c.execute("SELECT current_user")
            if c.fetchone()[0] in (settings.RUNTIME_ROLE, settings.OPERATIONS_ROLE):
                raise CommandError("Use the separately authorised administration role.")
        if action == "site":
            org = (
                m.Organisation.objects.get(pk=as_uuid(o["org"]), synthetic=False)
                if o["org"]
                else m.Organisation.objects.create(name=label(o["organisation"]))
            )
            site = m.Site.objects.create(
                organisation=org,
                name=label(o["name"]),
                city=label(o["city"], 45),
                account=token(o["account"], "account alias"),
            )
        else:
            site = m.Site.objects.get(pk=as_uuid(o["site"]), organisation__synthetic=False)
        if action in ("recover", "suspend"):
            if not site.active:
                raise CommandError("The site is retired.")
            self.identity(action, o, site, authority)
            return
        with locked_site(
            site, timeout_ms=120000 if action in ("unfreeze", "export", "erase") else 15000
        ) as site:
            if not site.active and action not in ("export", "hold", "release", "erase"):
                raise CommandError("The site is retired.")
            if action == "site":
                event(site, action, authority)
                self.stdout.write(str(site.pk))
            elif action == "payer":
                code = o["payer"] or ""
                if not re.fullmatch("[A-Z]{2,10}", code):
                    raise CommandError("Use a two to ten letter payer code.")
                payer = m.Payer.objects.create(site=site, name=label(o["name"]), code=code)
                event(site, action, authority, {"payer": str(payer.pk)})
            elif action in ("invite", "assign"):
                self.identity(action, o, site, authority)
            elif action == "reconcile":
                reconcile_issue(site, authority, o["issue"], o["reference"])
            elif action == "handoff":
                if not o["username"]:
                    raise CommandError("Specify the suspended username.")
                person = m.Membership.objects.get(
                    site=site, user__username=o["username"], user__is_active=False
                )
                reassign(None, person)
                event(site, action, authority, {"member": str(person.id)})
            elif action in ("hold", "release"):
                site.legal_hold = action == "hold"
                site.save(update_fields=["legal_hold"])
                event(site, action, authority)
            elif action == "unfreeze":
                report = verify(site)
                if report["errors"]:
                    raise CommandError("Resolve every integrity error before lifting this hold.")
                site.frozen = False
                site.save(update_fields=["frozen"])
                event(site, action, authority, {"sequence": report["sequence"]})
            elif action == "retire":
                through = day(o["through"], "inclusive retention date", future=True)
                if through < timezone.localdate():
                    raise CommandError("The retention date must be today or later.")
                site.active = False
                site.retired_at = timezone.now()
                site.retain_until = through
                site.save()
                event(site, action, authority, {"through": through.isoformat()})
            elif action == "export":
                offboard(site, authority, o["out"], self.stdout)
            elif action == "erase":
                expire_site(site, authority, o["confirm"])
                self.stdout.write(
                    "Retired operational records erased. Record proof in the external erasure register."
                )

    def _validate_role(self, o):
        if o["role"] not in m.Membership.Role.values:
            raise CommandError("Select finance, accounts, billing or auditor.")
        if o["hours"] is not None and (o["role"] != "auditor" or not 1 <= o["hours"] <= 24):
            raise CommandError("Time-limited support must be read only and expire within 24 hours.")
        return timezone.now() + timedelta(hours=o["hours"]) if o["hours"] else None

    def identity(self, action, o, site, authority):
        name = o["username"] or ""
        if not re.fullmatch("[a-z][a-z0-9.-]{3,48}", name) or name.startswith("demo."):
            raise CommandError("Use a distinct lowercase staff username.")
        User = get_user_model()
        if action == "invite":
            expires = self._validate_role(o)
            if User.objects.filter(username=name).exists():
                raise CommandError("Account already exists. Use assign to grant site access.")
            user = User.objects.create_user(
                username=name, first_name=label(o["first"]), last_name=label(o["last"])
            )
            member = m.Membership.objects.create(
                site=site, user=user, role=o["role"], valid_until=expires
            )
            event(site, action, authority, {"member": str(member.id), "role": member.role})
        elif action == "assign":
            expires = self._validate_role(o)
            user = User.objects.filter(username=name, is_active=True).first()
            if not user or user.memberships.filter(site__organisation__synthetic=True).exists():
                raise CommandError("Active non-synthetic account required.")
            if m.Membership.objects.filter(site=site, user=user).exists():
                raise CommandError("Staff member already assigned to this hospital.")
            member = m.Membership.objects.create(
                site=site, user=user, role=o["role"], valid_until=expires
            )
            event(site, action, authority, {"member": str(member.id), "role": member.role})
            self.stdout.write("Site membership added.")
            return
        else:
            member = m.Membership.objects.select_related("user").get(site=site, user__username=name)
            user = member.user
            if user.memberships.filter(site__organisation__synthetic=True).exists():
                raise CommandError("Demo identities are isolated.")
            if action == "recover" and (
                not member.active or (member.valid_until and member.valid_until <= timezone.now())
            ):
                raise CommandError("Restore membership through dual approval first.")
            memberships = list(
                m.Membership.objects.select_related("site").filter(user=user).order_by("site_id")
            )
            user.set_unusable_password()
            user.is_active = action != "suspend"
            user.save(update_fields=["is_active", "password"])
            user.keys.all().delete()
            m.Enrollment.objects.filter(user=user).delete()
            frozen_sites = False
            for ms in memberships:
                with locked_site(ms.site) as target_site:
                    ms.version += 1
                    ms.save(update_fields=["version"])
                    for pending in m.Approval.objects.filter(
                        site=target_site, maker=ms, state="pending"
                    ):
                        stale(None, pending, "identity_reset")
                    event(target_site, action, authority, {"member": str(ms.id), "role": ms.role})
                    if (
                        action == "suspend"
                        and target_site.active
                        and m.Issue.objects.filter(site=target_site)
                        .filter(Q(owner=ms) | Q(deputy=ms))
                        .exclude(state="resolved")
                        .exists()
                    ):
                        try:
                            reassign(None, ms)
                        except Invalid:
                            # Emergency suspension must always win, even at an understaffed site.
                            target_site.frozen = True
                            target_site.save(update_fields=["frozen"])
                            event(
                                target_site, "handoff_required", authority, {"member": str(ms.pk)}
                            )
                            frozen_sites = True
            if action == "suspend":
                if frozen_sites:
                    self.stderr.write(
                        "Access revoked. Site frozen until two active operators can accept handoff."
                    )
                else:
                    self.stdout.write("Access revoked and outstanding responsibilities reassigned.")
                return
        invite = secrets.token_urlsafe(36)
        destination = private_destination(o["out"])
        enrollment = m.Enrollment.objects.create(
            user=user, token_hash=protect(invite), expires=timezone.now() + timedelta(minutes=30)
        )
        receipt = str(uuid4())
        with workspace(site, write=True):
            event(
                site,
                "invitation_authorized",
                authority,
                {"delivery": receipt, "member": str(member.pk)},
            )
        transaction.on_commit(
            lambda: deliver(
                site,
                authority,
                destination,
                (invite + "\n").encode("ascii"),
                receipt,
                self.stdout,
                enrollment=enrollment,
            )
        )
