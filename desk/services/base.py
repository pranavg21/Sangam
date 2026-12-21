"""Shared transaction, permission and audit primitives. Business rules live with each service."""

import contextlib
import hashlib
import json

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from desk.models import Audit, Membership

FINANCE = Membership.Role.FINANCE
ACCOUNTS = Membership.Role.ACCOUNTS
BILLING = Membership.Role.BILLING
READONLY = Membership.Role.AUDITOR


class Invalid(Exception):
    """Safe to expose. Never place a raw uploaded value in this message."""


class Conflict(Invalid):
    """Current state differs from what the user reviewed."""


def digest(value):
    data = json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def active_members():
    return (
        Membership.objects.filter(active=True, user__is_active=True, site__active=True)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=timezone.now()))
        .select_related("user", "site", "site__organisation")
    )


def require(actor, *roles):
    if not actor.active or actor.role not in (FINANCE, *roles):
        raise PermissionDenied


def current(instance, version):
    if str(instance.version) != str(version):
        raise Conflict("This record changed. Refresh it and review the latest figures.")


def acquire(site_id):
    """One writer per small hospital. Credit and line locks remain a database backstop."""
    if not connection.in_atomic_block:
        raise RuntimeError("An explicit transaction is required.")
    with connection.cursor() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,42))", [str(site_id)])


def scope(site_id, *, timeout_ms=15000):
    if not connection.in_atomic_block:
        raise RuntimeError("Cannot set scope on an unbounded connection.")
    with connection.cursor() as c:
        c.execute(
            "SELECT set_config('sangam.site',%s,true), set_config('lock_timeout','3000ms',true), set_config('statement_timeout',%s,true)",
            [str(site_id), f"{int(timeout_ms)}ms"],
        )


@contextlib.contextmanager
def workspace(site, *, write=False, snapshot=False, timeout_ms=15000):
    """One scope per transaction. Never expose lazy results outside this context."""
    if snapshot and (write or connection.in_atomic_block):
        raise RuntimeError("A read snapshot must start its own transaction.")
    with transaction.atomic():
        with connection.cursor() as c:
            if snapshot:
                # All panels in a read must describe the same committed ledger revision.
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            c.execute("SELECT nullif(current_setting('sangam.site',true),'')")
            prev = c.fetchone()[0]
        if prev and prev != str(site.pk):
            raise PermissionDenied
        scope(site.pk, timeout_ms=timeout_ms)
        if write:
            acquire(site.pk)
        yield
    if connection.in_atomic_block and not prev:
        with connection.cursor() as c:
            c.execute("SELECT set_config('sangam.site','',true)")


def audit_hash(site_id, order, actor_id, kind, subject, summary, data, previous):
    return digest(
        [str(site_id), order, str(actor_id or ""), kind, str(subject), summary, data, previous]
    )


def audit(actor, kind, target, summary, data=None):
    site_id = actor.site_id if actor else target.pk
    return audit_many(site_id, actor, [(kind, target, summary, data)])[0]


def audit_many(site_id, actor, events):
    """Allocate the event sequence once under the site lock. All appends share the change transaction."""
    if actor and actor.site_id != site_id:
        raise PermissionDenied
    acquire(site_id)
    last = Audit.objects.filter(site_id=site_id).first()
    order, previous = (last.order + 1, last.digest) if last else (1, "0" * 64)
    rows = []
    for kind, target, summary, details in events:
        subject = getattr(target, "pk", target)
        data = dict(details or {})
        data["at"] = timezone.now().isoformat()
        fingerprint = audit_hash(
            site_id, order, actor.pk if actor else None, kind, subject, summary, data, previous
        )
        rows.append(
            Audit(
                site_id=site_id,
                actor=actor,
                kind=kind,
                subject=subject,
                summary=summary,
                data=data,
                order=order,
                previous=previous,
                digest=fingerprint,
            )
        )
        previous = fingerprint
        order += 1
    return Audit.objects.bulk_create(rows, batch_size=300)


def eligible_owners(site_id):
    """An open obligation needs permanent operators in the same active site."""
    return active_members().filter(site_id=site_id, valid_until=None).exclude(role=READONLY)


def available_owners(actor, *, banking=False):
    return select_owners(actor.site_id, banking=banking)


def select_owners(site_id, *, banking=False):
    members = list(eligible_owners(site_id).order_by("user__first_name", "pk"))
    if len(members) < 2:
        raise Invalid("Assign two active team members before entering financial records.")
    role = ACCOUNTS if banking else BILLING
    member = next(
        (m for m in members if m.role == role),
        next((m for m in members if m.role == FINANCE), members[0]),
    )
    deputy = next((m for m in members if m.role == FINANCE and m.pk != member.pk), None)
    return member, deputy or next(m for m in members if m.pk != member.pk)


def ensure_writer(actor):
    acquire(actor.site_id)
    latest = active_members().filter(pk=actor.pk).first()
    if not latest or latest.version != actor.version or latest.role != actor.role:
        raise PermissionDenied
    if latest.site.frozen:
        raise Invalid(
            "Changes are paused for an integrity review. Follow the local continuity procedure."
        )
    if latest.site.organisation.synthetic != settings.DEMO:
        raise PermissionDenied
    return latest


def initial_check():
    """A running worker must not own or bypass any site's financial tables."""
    with connection.cursor() as c:
        c.execute("""SELECT current_user, rolsuper OR rolbypassrls OR rolcreaterole OR rolreplication OR rolcreatedb,
              pg_has_role(current_user, t.relowner,'MEMBER'),
              t.relrowsecurity AND t.relforcerowsecurity
            FROM pg_roles,pg_class t WHERE rolname=current_user AND t.oid='desk_run'::regclass""")
        user, bypass, owner, secured = c.fetchone()
    if user != settings.RUNTIME_ROLE or bypass or owner or not secured:
        raise PermissionDenied
